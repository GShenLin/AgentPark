"""Environment shared by native Antigravity login, models and execution."""
from src.runtime_environment import PROJECT_GOOGLE_CLOUD_LOCATION


def configure_native_environment(env: dict[str, str]) -> None:
    for key in ("URL", "API_KEY", "WIRE_PROTOCOL", "MODELS"):
        env.pop(f"AGY_LLM_GATEWAY_{key}", None)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    env["GOOGLE_CLOUD_LOCATION"] = PROJECT_GOOGLE_CLOUD_LOCATION
