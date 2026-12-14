"""Select a runner at bot startup."""


async def select_runner(backend: str, model: str | None = None):
    if backend in ("ollama", "mlx", "local"):
        from runners.local import LocalRunner
        runner = LocalRunner.from_env(backend)
        active = runner.set_model(model)
        print(f"[{backend}] active model: {active}")
        return runner

    if backend == "deepinfra":
        from runners.deepinfra import DeepInfraRunner
        runner = DeepInfraRunner.from_env(model=model)
        active = await runner.set_model(model)
        print(f"[deepinfra] active model: {active.model_id}")
        return runner

    if backend == "fireworks":
        from runners.fireworks import FireworksRunner
        runner = FireworksRunner()
        active = await runner.set_model(model)
        print(f"[fireworks] active model: {active}")
        return runner

    if backend == "codex":
        from runners.codex import CodexRunner
        return CodexRunner(model=model)

    from runners.claude import ClaudeRunner
    return ClaudeRunner()
