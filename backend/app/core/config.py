from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    frontend_origin: str = "http://localhost:3000"
    database_url: str = "postgresql+asyncpg://boundless:boundless_dev@127.0.0.1:54329/boundless"
    llm_provider: str = "mlx"
    llm_base_url: str = "http://127.0.0.1:8088/v1"
    llm_model: str = "lukey03/Qwen3.5-9B-abliterated-MLX-4bit"
    llm_api_key: str = "none"
    deepseek_api_key: str = ""
    llm_timeout_seconds: float = 240
    llm_context_window: int = 131072
    llm_max_output_tokens: int = 1200
    llm_temperature: float = 0.82
    # hash (local, default), ollama, openai-compatible, or none.
    embedding_provider: str = "hash"
    embedding_model: str = ""
    embedding_base_url: str = ""
    # Store raw state-interpreter output on each turn's diagnostics (structured output only).
    state_debug: bool = False
    # Tests run each case in its own event loop; pooled asyncpg connections cannot cross loops.
    db_null_pool: bool = False
    host_mlx_supported: bool = False
    mlx_host_base_url: str = "http://host.docker.internal:8088/v1"
    mlx_launcher_base_url: str = "http://127.0.0.1:8091"
    # Set inside Docker (e.g. host.docker.internal) so loopback model endpoints typed in
    # Settings (127.0.0.1, localhost) reach servers on the host on any OS. Empty for native runs.
    host_loopback_alias: str = ""
    portrait_storage_dir: str = str(ROOT_DIR / "data" / "portraits")

    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )


settings = Settings()
