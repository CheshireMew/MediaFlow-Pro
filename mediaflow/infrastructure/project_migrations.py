from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .project_migrations_v1_v8 import (
    migrate_v1_to_v2,
    migrate_v2_to_v3,
    migrate_v3_to_v4,
    migrate_v4_to_v5,
    migrate_v5_to_v6,
    migrate_v6_to_v7,
    migrate_v7_to_v8,
    migrate_v8_to_v9,
)
from .project_migrations_v9_v16 import (
    migrate_v9_to_v10,
    migrate_v10_to_v11,
    migrate_v11_to_v12,
    migrate_v12_to_v13,
    migrate_v13_to_v14,
    migrate_v14_to_v15,
    migrate_v15_to_v16,
    migrate_v16_to_v17,
)
from .project_migrations_v17_v24 import (
    migrate_v17_to_v18,
    migrate_v18_to_v19,
    migrate_v19_to_v20,
    migrate_v20_to_v21,
    migrate_v21_to_v22,
    migrate_v22_to_v23,
    migrate_v23_to_v24,
    migrate_v24_to_v25,
)
from .project_migrations_v25_v32 import (
    migrate_v25_to_v26,
    migrate_v26_to_v27,
    migrate_v27_to_v28,
    migrate_v28_to_v29,
    migrate_v29_to_v30,
    migrate_v30_to_v31,
    migrate_v31_to_v32,
    migrate_v32_to_v33,
)
from .project_migrations_v33_v40 import (
    migrate_v33_to_v34,
    migrate_v34_to_v35,
    migrate_v35_to_v36,
    migrate_v36_to_v37,
    migrate_v37_to_v38,
    migrate_v38_to_v39,
    migrate_v39_to_v40,
)
from .project_migrations_v40_v47 import migrate_v40_to_v41, migrate_v41_to_v42
from .project_migrations_v42_v49 import (
    migrate_v42_to_v43,
    migrate_v43_to_v44,
    migrate_v44_to_v45,
    migrate_v45_to_v46,
    migrate_v46_to_v47,
    migrate_v47_to_v48,
    migrate_v48_to_v49,
)
from .project_migrations_v50 import migrate_v49_to_v50
from .project_migrations_v51 import migrate_v50_to_v51
from .project_migrations_v52 import migrate_v51_to_v52
from .project_migrations_v53 import migrate_v52_to_v53
from .project_migrations_v54 import migrate_v53_to_v54
from .project_migrations_v55 import migrate_v54_to_v55
from .project_migrations_v56 import migrate_v55_to_v56
from .project_migrations_v57 import migrate_v56_to_v57
from .project_migrations_v58 import migrate_v57_to_v58
from .project_migrations_v59 import migrate_v58_to_v59
from .project_migrations_v60 import migrate_v59_to_v60
from .project_migrations_v61 import migrate_v60_to_v61


@dataclass(frozen=True, slots=True)
class ProjectMigration:
    source_version: int
    target_version: int
    apply: Callable[[object], None] | None = None
    apply_with_runtime: Callable[[object, Path | None], None] | None = None

    def execute(
        self,
        workspace: object,
        *,
        chromium: Path | None,
    ) -> None:
        if self.apply_with_runtime is not None:
            self.apply_with_runtime(workspace, chromium)
            return
        if self.apply is None:
            raise RuntimeError(
                f"Project migration {self.source_version} has no implementation"
            )
        self.apply(workspace)


PROJECT_MIGRATIONS = (
    ProjectMigration(1, 2, migrate_v1_to_v2),
    ProjectMigration(2, 3, migrate_v2_to_v3),
    ProjectMigration(3, 4, migrate_v3_to_v4),
    ProjectMigration(4, 5, migrate_v4_to_v5),
    ProjectMigration(5, 6, migrate_v5_to_v6),
    ProjectMigration(6, 7, migrate_v6_to_v7),
    ProjectMigration(7, 8, migrate_v7_to_v8),
    ProjectMigration(8, 9, migrate_v8_to_v9),
    ProjectMigration(9, 10, migrate_v9_to_v10),
    ProjectMigration(10, 11, migrate_v10_to_v11),
    ProjectMigration(11, 12, migrate_v11_to_v12),
    ProjectMigration(12, 13, migrate_v12_to_v13),
    ProjectMigration(13, 14, migrate_v13_to_v14),
    ProjectMigration(14, 15, migrate_v14_to_v15),
    ProjectMigration(15, 16, migrate_v15_to_v16),
    ProjectMigration(16, 17, migrate_v16_to_v17),
    ProjectMigration(17, 18, migrate_v17_to_v18),
    ProjectMigration(18, 19, migrate_v18_to_v19),
    ProjectMigration(19, 20, migrate_v19_to_v20),
    ProjectMigration(20, 21, migrate_v20_to_v21),
    ProjectMigration(21, 22, migrate_v21_to_v22),
    ProjectMigration(22, 23, migrate_v22_to_v23),
    ProjectMigration(23, 24, migrate_v23_to_v24),
    ProjectMigration(24, 25, migrate_v24_to_v25),
    ProjectMigration(25, 26, migrate_v25_to_v26),
    ProjectMigration(26, 27, migrate_v26_to_v27),
    ProjectMigration(27, 28, migrate_v27_to_v28),
    ProjectMigration(28, 29, migrate_v28_to_v29),
    ProjectMigration(29, 30, migrate_v29_to_v30),
    ProjectMigration(30, 31, migrate_v30_to_v31),
    ProjectMigration(31, 32, migrate_v31_to_v32),
    ProjectMigration(32, 33, migrate_v32_to_v33),
    ProjectMigration(33, 34, migrate_v33_to_v34),
    ProjectMigration(34, 35, migrate_v34_to_v35),
    ProjectMigration(
        35,
        36,
        apply_with_runtime=lambda workspace, chromium: migrate_v35_to_v36(
            workspace,
            chromium=chromium,
        ),
    ),
    ProjectMigration(36, 37, migrate_v36_to_v37),
    ProjectMigration(37, 38, migrate_v37_to_v38),
    ProjectMigration(38, 39, migrate_v38_to_v39),
    ProjectMigration(39, 40, migrate_v39_to_v40),
    ProjectMigration(40, 41, migrate_v40_to_v41),
    ProjectMigration(41, 42, migrate_v41_to_v42),
    ProjectMigration(42, 43, migrate_v42_to_v43),
    ProjectMigration(43, 44, migrate_v43_to_v44),
    ProjectMigration(44, 45, migrate_v44_to_v45),
    ProjectMigration(
        45,
        46,
        apply_with_runtime=lambda workspace, chromium: migrate_v45_to_v46(
            workspace,
            chromium=chromium,
        ),
    ),
    ProjectMigration(46, 47, migrate_v46_to_v47),
    ProjectMigration(47, 48, migrate_v47_to_v48),
    ProjectMigration(48, 49, migrate_v48_to_v49),
    ProjectMigration(49, 50, migrate_v49_to_v50),
    ProjectMigration(50, 51, migrate_v50_to_v51),
    ProjectMigration(51, 52, migrate_v51_to_v52),
    ProjectMigration(52, 53, migrate_v52_to_v53),
    ProjectMigration(53, 54, migrate_v53_to_v54),
    ProjectMigration(54, 55, migrate_v54_to_v55),
    ProjectMigration(55, 56, migrate_v55_to_v56),
    ProjectMigration(56, 57, migrate_v56_to_v57),
    ProjectMigration(57, 58, migrate_v57_to_v58),
    ProjectMigration(58, 59, migrate_v58_to_v59),
    ProjectMigration(59, 60, migrate_v59_to_v60),
    ProjectMigration(60, 61, migrate_v60_to_v61),
)

MIGRATION_BY_SOURCE_VERSION = {migration.source_version: migration for migration in PROJECT_MIGRATIONS}
