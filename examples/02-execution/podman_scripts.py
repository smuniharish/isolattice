"""Run a shell script with positional arguments and explicitly inherited variables."""

import argparse
import asyncio

from isolattice import (
    EnvironmentInheritanceRequest,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    ShellExecutionRequest,
    inherit_environment,
)

SCRIPT = """
[ "$#" -eq 2 ] && [ "$1" = "two words" ] && [ "$2" = '$(touch /tmp/pwned)' ] || exit 90
[ "$APP_MODE" = demo ] || exit 91
[ -z "${HOST_SECRET+x}" ] || exit 92
[ ! -e /tmp/pwned ] || exit 93
printf "args=%s|%s mode=%s" "$1" "$2" "$APP_MODE"
"""


async def main(connection: str, image: str) -> None:
    host = {"APP_MODE": "demo", "HOST_SECRET": "never-forwarded"}
    environment = inherit_environment(EnvironmentInheritanceRequest(("APP_MODE",), host))
    policy = SandboxPolicy(execution_timeout=60)
    async with (
        Sandbox(
            SandboxConfiguration(
                backend=PodmanBackend(
                    PodmanBackendConfiguration(connection=connection, image=image)
                )
            )
        ) as sandbox,
        await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
    ):
        result = await instance.run(
            ExecutionRequest.shell(
                ShellExecutionRequest(
                    SCRIPT,
                    args=(
                        "two words",
                        "$(touch /tmp/pwned)",
                    ),
                    environment=environment,
                )
            )
        )
    if result.exit_code != 0 or not result.termination.resources_released:
        raise RuntimeError(f"script contract failed with exit code {result.exit_code}")
    print("Script output:", result.stdout.decode())
    print("Arguments passed without shell re-parsing: True")
    print("Non-allowlisted host variable forwarded: False")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True)
    parser.add_argument("--image", required=True, help="Local image containing /bin/sh")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
