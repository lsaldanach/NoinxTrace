"""Limits that end a measurement before it can exhaust the machine."""

from dataclasses import dataclass

MIB = 1024 * 1024


@dataclass(frozen=True)
class StopConditions:
    max_seconds: float
    max_rss_bytes: int = 1024 * MIB
    min_free_disk_bytes: int = 2048 * MIB
    max_database_bytes: int = 1024 * MIB
    max_error_rate: float | None = 0.5
    min_attempts: int = 50

    def check(
        self,
        *,
        elapsed: float,
        rss: int,
        free_disk: int,
        database: int = 0,
        attempts: int = 0,
        errors: int = 0,
    ) -> str | None:
        """Return why the run must stop, or None to continue."""
        if rss > self.max_rss_bytes:
            return "memory"
        if free_disk < self.min_free_disk_bytes:
            return "disk_free"
        if database > self.max_database_bytes:
            return "database_size"
        if (
            self.max_error_rate is not None
            and attempts >= self.min_attempts
            and errors / attempts > self.max_error_rate
        ):
            return "error_rate"
        if elapsed >= self.max_seconds:
            return "duration"
        return None
