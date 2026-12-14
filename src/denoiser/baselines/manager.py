"""
Baseline manager using LanceDB for vector persistence.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import lancedb
import numpy as np
import pyarrow as pa

from denoiser.baselines.models import BaselineMetadata
from denoiser.clustering.models import Cluster
from denoiser.config import settings
from denoiser.detection.log_level import baseline_level, is_new_failure, pattern_level
from denoiser.exceptions import BaselineError
from denoiser.logging import get_logger

logger = get_logger(__name__)


class BaselineManager:
    """Manages the creation, loading, and querying of historical baselines using LanceDB."""

    # Schema for the LanceDB table storing cluster centroids
    _schema = pa.schema([
        pa.field("cluster_id", pa.int32()),
        pa.field("centroid", pa.list_(pa.float32(), -1)),  # -1 allows variable length depending on embedding_dimension
        pa.field("size", pa.int32()),
        pa.field("representative_template", pa.string()),
        pa.field("representative_raw", pa.string()),
    ])

    def __init__(self, path: Path | str | None = None, org_id: str | None = None) -> None:
        """
        Parameters
        ----------
        path : Path | str | None
            The path to the baseline directory. Can be a local path,
            or a remote URI (e.g., sld://name or s3://bucket/key).
        org_id : str | None
            The organization ID for tenant isolation.
        """
        self.raw_path = str(path) if path else str(settings.default_baseline_path)
        self.org_id = org_id
        self.path = self._resolve_path(self.raw_path)
        self.metadata_path = self.path / "metadata.json"
        self._db: lancedb.DBConnection | None = None
        self._table: lancedb.table.Table | None = None

    def _resolve_path(self, path_str: str) -> Path:
        """Resolve a potentially remote path to a local directory."""
        if path_str.startswith(("s3://", "sld://")):
            # It's a managed baseline.
            # Local cache: ~/.sld/baselines/<org_id>/<name>
            name = path_str.replace("s3://", "").replace("sld://", "").split("/")[0]

            # Scoped path for multi-tenancy
            scope = self.org_id if self.org_id else "default"
            cache_dir = Path.home() / ".sld" / "baselines" / scope / name

            if not cache_dir.exists():
                logger.info(f"Managed baseline '{name}' for tenant '{scope}' not found locally. Pulling...")
                from denoiser.integrations.storage import S3Storage
                storage = S3Storage()
                # S3 Key also includes org scope for true isolation
                remote_key = f"{scope}/{name}"
                if not storage.pull(remote_key, cache_dir):
                    raise BaselineError(f"Could not pull managed baseline '{name}' for tenant '{scope}' from S3.")

            return cache_dir

        return Path(path_str)

    def _get_db(self) -> lancedb.DBConnection:
        if self._db is None:
            self._db = lancedb.connect(str(self.path))
        return self._db

    def build(self, clusters: list[Cluster], total_logs: int) -> None:
        """Create a new baseline index from a list of clusters.

        Parameters
        ----------
        clusters : list[Cluster]
            The clusters to store (typically excluding the noise cluster -1).
        total_logs : int
            The total raw log count that produced these clusters.
        """
        logger.info("Building baseline index", extra={"path": str(self.path), "clusters": len(clusters)})

        if self.path.exists():
            # Rebuilding deletes the directory. Only ever delete one that is
            # a baseline: `-o .` or `-o ~/src` must not wipe the folder.
            if not self.path.is_dir() or (
                any(self.path.iterdir()) and not self.metadata_path.exists()
            ):
                raise BaselineError(
                    f"{self.path} exists and is not a baseline; refusing to overwrite it. "
                    "Choose a new output path."
                )
            import shutil
            logger.debug("Removing existing baseline", extra={"path": str(self.path)})
            shutil.rmtree(self.path)

        self.path.mkdir(parents=True)
        db = self._get_db()

        # Filter out noise cluster (-1) if we only want "known good"
        valid_clusters = [c for c in clusters if c.cluster_id != -1]

        # Fix the schema vector dimension dynamically
        dim = valid_clusters[0].centroid.shape[0] if valid_clusters else settings.embedding_dimension

        # PyArrow requires explicit sizing for vector similarity search in some versions
        # Let's create a dynamic schema
        dynamic_schema = pa.schema([
            pa.field("cluster_id", pa.int32()),
            pa.field("vector", pa.list_(pa.float32(), list_size=dim)), # LanceDB conventionally expects 'vector' for similarity search
            pa.field("size", pa.int32()),
            pa.field("representative_template", pa.string()),
            pa.field("representative_raw", pa.string()),
            pa.field("label", pa.string(), nullable=True),
            pa.field("is_acknowledged", pa.bool_()),
            # Worst log level among the pattern's templates (DEBUG=0 … FATAL=4).
            # The representative line alone may be milder than its cluster.
            pa.field("max_level", pa.int32(), nullable=True),
        ])

        data = []
        for c in valid_clusters:
            data.append({
                "cluster_id": c.cluster_id,
                "vector": c.centroid.astype(np.float32).tolist(),
                "size": c.size,
                "representative_template": c.representative_template,
                "representative_raw": c.representative_raw,
                "label": c.label,
                "is_acknowledged": c.is_acknowledged,
                "max_level": pattern_level(c.templates or [c.representative_template]),
            })

        if not data:
            logger.warning("No valid clusters to store in baseline (only noise found).")
            # Still create an empty table
            db.create_table("centroids", schema=dynamic_schema)
        else:
            db.create_table("centroids", data=data, schema=dynamic_schema)

        # Write metadata
        metadata = BaselineMetadata(
            version="1.0",
            created_at=datetime.now(UTC).isoformat(),
            embedding_model=settings.embedding_model,
            cluster_count=len(valid_clusters),
            total_logs_processed=total_logs,
            config_snapshot={
                "min_cluster_size": settings.min_cluster_size,
                "min_samples": settings.min_samples,
                "mode": settings.mode.value,
            },
        )

        with self.metadata_path.open("w", encoding="utf-8") as f:
            json.dump(dataclasses.asdict(metadata), f, indent=2)

        logger.info("Baseline built successfully.")

    def get_metadata(self) -> BaselineMetadata:
        """Load and return the baseline metadata."""
        if not self.metadata_path.exists():
            raise BaselineError(f"Baseline metadata not found at {self.metadata_path}")

        try:
            with self.metadata_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return BaselineMetadata(**data)
        except Exception as e:
            raise BaselineError(f"Failed to read baseline metadata: {e}") from e

    def load(self) -> lancedb.table.Table:
        """Load the centroids table for querying.

        Returns
        -------
        lancedb.table.Table
            The LanceDB table object.
        """
        if not self.path.exists():
            raise BaselineError(f"Baseline index not found at {self.path}")

        try:
            db = self._get_db()
            self._table = db.open_table("centroids")
            return self._table
        except Exception as e:
            raise BaselineError(f"Failed to open baseline table: {e}") from e

    def check_compatible(self) -> None:
        """Refuse a baseline whose vectors came from a different embedding model.

        Distances between embeddings from two different models are meaningless,
        and a dimension mismatch fails deep inside LanceDB with an opaque error.
        """
        meta = self.get_metadata()
        if meta.embedding_model != settings.embedding_model:
            raise BaselineError(
                f"Baseline {self.raw_path} was built with embedding model "
                f"'{meta.embedding_model}', but this run uses '{settings.embedding_model}'. "
                "Rebuild the baseline or set SLD_EMBEDDING_MODEL to match."
            )

    def list_clusters(self) -> list[dict[str, Any]]:
        """Every stored cluster (without its vector), ordered by cluster id."""
        rows = self.load().to_arrow().drop_columns(["vector"]).to_pylist()
        return sorted(rows, key=lambda r: r["cluster_id"])

    def get_cluster(self, cluster_id: int) -> dict[str, Any] | None:
        """One stored cluster by id, or ``None`` when the baseline has no such id."""
        rows = self.load().search().where(f"cluster_id = {int(cluster_id)}").limit(1).to_list()
        return rows[0] if rows else None

    def search(self, query_vectors: np.ndarray, k: int = 1) -> list[list[dict[str, Any]]]:
        """Search the baseline for the k nearest neighbors for a batch of vectors.

        Distance is **cosine** distance (``1 - cosine similarity``, 0 = same
        direction). The anomaly thresholds in the config are cosine distances,
        so the search has to use the same metric: LanceDB's default is squared
        L2, which for unit-length embeddings is twice the cosine distance and
        put almost everything past the "high risk" threshold.

        Parameters
        ----------
        query_vectors : np.ndarray
            2D array of query vectors.
        k : int
            Number of nearest neighbors to retrieve.

        Returns
        -------
        list[list[dict[str, Any]]]
            A list where each element corresponds to a query vector, containing a list
            of the k nearest baseline centroids and their distances.
        """
        table = self.load()
        if table.count_rows() == 0:
            return [[] for _ in range(len(query_vectors))]

        results = []
        for vector in query_vectors:
            res = (
                table.search(vector.astype(np.float32))
                .distance_type("cosine")
                .limit(k)
                .to_list()
            )
            results.append(res)

        return results

    def update_cluster_metadata(
        self,
        cluster_id: int,
        label: str | None = None,
        is_acknowledged: bool | None = None
    ) -> bool:
        """Update metadata for a specific cluster in the baseline.

        Values are passed to LanceDB as Python values, not spliced into SQL, so
        a label such as ``it's the nightly job`` is stored as written.

        Raises
        ------
        BaselineError
            When the baseline has no cluster with this id.

        Returns
        -------
        bool
            True when a field was updated; False when nothing was asked for.
        """
        table = self.load()

        updates: dict[str, Any] = {}
        if label is not None:
            updates["label"] = label
        if is_acknowledged is not None:
            updates["is_acknowledged"] = bool(is_acknowledged)

        if not updates:
            return False

        where = f"cluster_id = {int(cluster_id)}"
        if table.count_rows(where) == 0:
            raise BaselineError(f"Pattern {cluster_id} is not in baseline {self.raw_path}.")

        table.update(where=where, values=updates)
        logger.info(f"Updated metadata for cluster {cluster_id} in {self.path}")
        return True

    def merge(self, clusters: list[Cluster], total_logs: int) -> tuple[int, int]:
        """Fold new known-good clusters into this baseline.

        A new cluster whose centroid is within the "known" threshold of an
        existing one is absorbed into it: the stored centroid moves to the
        size-weighted mean and the size grows. A cluster at a failure level its
        nearest pattern does not have (an ERROR next to DEBUG lines) is never
        absorbed, because the scorer would still flag it as new against that
        milder pattern; it is added as its own. Anything further away is added
        as a new cluster with the next free id. Labels and acknowledgements on
        existing clusters are kept, and existing ids never change, so
        ``label``/``acknowledge``/``explain`` keep pointing at the same thing.

        Returns
        -------
        tuple[int, int]
            ``(merged, added)`` cluster counts.
        """
        self.check_compatible()
        table = self.load()
        meta = self.get_metadata()

        valid = [c for c in clusters if c.cluster_id != -1]
        if "max_level" not in table.schema.names:
            # Baseline from before max_level was stored: add it, empty, so the
            # rows written below fit the schema. Empty falls back to the
            # representative line (see baseline_level).
            table.add_columns({"max_level": "CAST(NULL AS INT)"})
        existing = {r["cluster_id"]: r for r in table.to_arrow().to_pylist()}
        next_id = max(existing, default=-1) + 1
        threshold = settings.anomaly_threshold_low

        merged = 0
        new_rows = []
        for c in valid:
            level = pattern_level(c.templates or [c.representative_template])
            nearest = None
            if existing:
                hits = (
                    table.search(c.centroid.astype(np.float32))
                    .distance_type("cosine")
                    .limit(1)
                    .to_list()
                )
                nearest = hits[0] if hits else None

            if (
                nearest is not None
                and float(nearest["_distance"]) < threshold
                and not is_new_failure(level, baseline_level(nearest))
            ):
                row = existing[nearest["cluster_id"]]
                old_size, new_size = int(row["size"]), int(c.size)
                total = max(old_size + new_size, 1)
                centroid = (
                    np.asarray(row["vector"], dtype=np.float32) * old_size
                    + c.centroid.astype(np.float32) * new_size
                ) / total
                row["vector"] = centroid.tolist()
                row["size"] = old_size + new_size
                levels = [x for x in (baseline_level(row), level) if x is not None]
                row["max_level"] = max(levels) if levels else None
                values: dict[str, Any] = {"vector": row["vector"], "size": row["size"]}
                if row["max_level"] is not None:
                    values["max_level"] = row["max_level"]
                table.update(where=f"cluster_id = {int(row['cluster_id'])}", values=values)
                merged += 1
            else:
                new_rows.append({
                    "cluster_id": next_id,
                    "vector": c.centroid.astype(np.float32).tolist(),
                    "size": c.size,
                    "representative_template": c.representative_template,
                    "representative_raw": c.representative_raw,
                    "label": c.label,
                    "is_acknowledged": c.is_acknowledged,
                    "max_level": level,
                })
                next_id += 1

        if new_rows:
            table.add(new_rows)

        meta.cluster_count = table.count_rows()
        meta.total_logs_processed += total_logs
        meta.config_snapshot = {**meta.config_snapshot, "updated_at": datetime.now(UTC).isoformat()}
        with self.metadata_path.open("w", encoding="utf-8") as f:
            json.dump(dataclasses.asdict(meta), f, indent=2)

        return merged, len(new_rows)


def split_noise(
    clusters: list[Cluster],
    unique_templates: list[str],
    vectors: np.ndarray,
    template_to_records: dict[str, list[Any]],
    template_to_counts: dict[str, int],
) -> list[Cluster]:
    """Give each noise template its own cluster before it goes into a baseline.

    HDBSCAN puts templates that fit no dense group in cluster -1, and the
    baseline drops -1. For a *known-good* sample that silently forgets every
    rare-but-normal line, so the next ``analyze`` flags them as new. A baseline
    should remember everything it was shown: each noise template is kept as a
    single-template cluster with its own vector as the centroid.
    """
    noise = [c for c in clusters if c.cluster_id == -1]
    if not noise:
        return clusters

    kept = [c for c in clusters if c.cluster_id != -1]
    next_id = max((c.cluster_id for c in kept), default=-1) + 1
    index = {t: i for i, t in enumerate(unique_templates)}

    for template in noise[0].templates:
        records = template_to_records.get(template, [])
        first = records[0] if records else None
        kept.append(
            Cluster(
                cluster_id=next_id,
                centroid=np.asarray(vectors[index[template]], dtype=np.float32),
                size=template_to_counts.get(template, 0),
                representative_template=template,
                representative_raw=first.raw_text if first else template,
                representative_source=first.source if first else "-",
                representative_line=first.line_number if first else 0,
                templates=[template],
            )
        )
        next_id += 1

    return sorted(kept, key=lambda c: c.size, reverse=True)
