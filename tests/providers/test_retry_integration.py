"""Integration: runtime_factory wraps the provider in RetryingProvider when
retry.enabled is true."""



from ayder_cli.application.runtime_factory import create_runtime
from ayder_cli.core.config import Config, RetryConfigSection
from ayder_cli.providers.retry import RetryingProvider


def _minimal_config(retry_enabled: bool, driver: str = "openai") -> Config:
    return Config(
        provider="openai",
        driver=driver,
        base_url="http://localhost:11434/v1",
        api_key="test",
        model="m",
        retry=RetryConfigSection(enabled=retry_enabled),
    )


def test_runtime_factory_wraps_provider_when_retry_enabled(tmp_path):
    cfg = _minimal_config(retry_enabled=True, driver="openai")
    rt = create_runtime(config=cfg, project_root=str(tmp_path))
    assert isinstance(rt.llm_provider, RetryingProvider)


def test_runtime_factory_leaves_provider_unwrapped_when_retry_disabled(tmp_path):
    cfg = _minimal_config(retry_enabled=False, driver="openai")
    rt = create_runtime(config=cfg, project_root=str(tmp_path))
    assert not isinstance(rt.llm_provider, RetryingProvider)
