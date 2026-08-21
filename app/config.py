from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "jira_sync"
    db_user: str = "postgres"
    db_password: str = ""
    # Optional escape hatch: when set, this wins over the individual DB_* values.
    database_url: str = ""
    db_echo: bool = False
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_connect_timeout: int = 10

    # Jira REST API credentials (required: this is how all data is fetched).
    jira_base_url: str = ""
    jira_email: str = ""
    jira_api_token: str = ""

    # Which issues to keep in sync. Leave both blank to sync every issue you can see.
    jira_projects: str = ""  # comma-separated keys, e.g. "BW,OPS"
    jira_jql: str = ""  # full JQL; overrides jira_projects when set

    http_timeout: int = 60
    http_max_retries: int = 5
    sync_page_size: int = 100
    # Re-fetch a small window before the cursor. Jira's `updated` has minute precision in
    # JQL, so without an overlap an issue changed in the same minute as the cursor can be
    # missed. Upserts are idempotent, so re-fetching is free.
    sync_overlap_minutes: int = 2
    # 0 = no limit. Useful to bound the very first run of a large instance.
    sync_max_issues: int = 0

    # Webhook spreadsheet fallback for projects this API account cannot browse.
    # Empty path = newest "Jira Capture*.xlsx" in the working directory.
    sheet_import_path: str = ""
    sheet_import_enabled: bool = True

    # Live Google Sheets read of the same webhook spreadsheet. Preferred over the
    # xlsx path when configured, so nobody has to download an export by hand.
    google_sheet_id: str = ""
    google_sheet_tab: str = "Tasks"
    google_credentials_path: str = "credentials.json"
    google_sheet_enabled: bool = True

    log_level: str = "INFO"
    auto_create_tables: bool = True

    # Dashboard process refreshes Jira + sheet + bandwidth on this interval.
    # 0 disables the in-process scheduler (use cron / Task Scheduler instead).
    auto_refresh_minutes: int = 60
    # Seconds to wait after boot before the first scheduled refresh.
    auto_refresh_initial_delay_seconds: int = 60

    @property
    def sqlalchemy_url(self) -> str:
        """Assemble the connection URL, percent-escaping credentials.

        Escaping matters: a password containing @ : / or # would otherwise break the
        URL's own syntax.
        """
        if self.database_url:
            return self.database_url
        credentials = quote_plus(self.db_user)
        if self.db_password:
            credentials += f":{quote_plus(self.db_password)}"
        return (
            f"postgresql+psycopg://{credentials}@{self.db_host}:{self.db_port}"
            f"/{self.db_name}"
        )

    @property
    def safe_sqlalchemy_url(self) -> str:
        """The connection URL with the password masked, for logs and error messages."""
        url = self.sqlalchemy_url
        if self.db_password:
            url = url.replace(quote_plus(self.db_password), "***")
        return url

    @property
    def jira_api_configured(self) -> bool:
        return bool(self.jira_base_url and self.jira_email and self.jira_api_token)

    @property
    def google_sheet_configured(self) -> bool:
        return bool(
            self.google_sheet_enabled
            and self.google_sheet_id
            and self.google_credentials_path
            and Path(self.google_credentials_path).exists()
        )

    @property
    def project_keys(self) -> list[str]:
        return [key.strip() for key in self.jira_projects.split(",") if key.strip()]

    def base_jql(self) -> str:
        """The scope of the sync, before the incremental `updated >= ...` clause."""
        if self.jira_jql:
            return self.jira_jql
        if self.project_keys:
            keys = ", ".join(self.project_keys)
            return f"project in ({keys})"
        return ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
