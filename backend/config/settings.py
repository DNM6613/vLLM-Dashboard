from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 5174

    API_KEY: str = Field(
        default="",
        validation_alias=AliasChoices("VLLM_DASHBOARD_API_KEY", "API_KEY"),
    )
    # audit 2026-11-04 D-34: explicit confirmation for open auth. When no
    # API_KEY is set the server binds 0.0.0.0 with the auth gate open —
    # startup is now refused unless the operator EXPLICITLY confirms by
    # setting this to the exact string "1". Strict "1" semantics: any other
    # value (or unset) is treated as "not confirmed". See
    # check_open_auth_policy() in backend/main.py.
    DEPLOY_ALLOW_OPEN_AUTH: str = ""
    SSH_STRICT_HOST_KEY: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "VLLM_DASHBOARD_SSH_STRICT_HOST_KEY", "SSH_STRICT_HOST_KEY"),
    )

    VLLM_PYTHON_PATH: str = ""
    # No mirror assumed by default: the download/CLI commands only inject
    # these when set (empty values are skipped). Point them at a mirror in
    # .env (or container env) when the host needs one.
    HF_ENDPOINT: str = ""
    PIP_INDEX_URL: str = ""

    API_TIMEOUT: float = 10.0
    BENCHMARK_TIMEOUT: float = 60.0
    # Read bound for one proxied vLLM chat generation (SSE stream): the max
    # gap between two frames, not a wall-clock cap (see
    # model_chat.stream_chat — connect/write/pool use short bounds). vLLM
    # streams tokens continuously, so a gap this large means a dead stall,
    # not a long generation; it must stay far above API_TIMEOUT.
    CHAT_TIMEOUT: float = 300.0
    STATUS_SYNC_TIMEOUT: float = 5.0
    SSH_CMD_TIMEOUT: int = 10
    # Wall-clock cap for remote hardware reads (nvidia-smi / sysinfo /
    # software info). Must stay below the frontend's 30s axios timeout so
    # the 504 reaches the UI before the client gives up.
    HARDWARE_PROBE_TIMEOUT: float = 25.0

    @property
    def SSH_CONNECT_TIMEOUT(self) -> int:
        return max(1, self.SSH_CMD_TIMEOUT // 2)

    @field_validator('API_PORT')
    @classmethod
    def validate_api_port(cls, v: int) -> int:
        if not (1 <= v <= 65535):
            raise ValueError("API_PORT must be between 1 and 65535")
        return v

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

settings = Settings()
