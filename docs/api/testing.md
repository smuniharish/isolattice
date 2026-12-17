# Conformance testing

`isolattice.testing` checks that your own extension implementations keep their
documented contracts. Each check takes one validated, frozen request model
(for example `ArtifactStoreCheck`) that names the extension under test and its
inputs. The checks have no test-framework dependency, so they run
under pytest, unittest or a deployment health check.
The artifact-store check covers publication, exclusive fetch destinations,
bounded reads, signature metadata and deletion; its sample signature is not a
cryptographic verification. It preserves both the check failure and any cleanup
failure. The placement check (synchronous, needs the `remote` extra) verifies that
a remote `PlacementStrategy` always returns a permutation of its candidates.
The authenticator check (also needs the `remote` extra) requires each valid token
to map, repeatedly, to exactly its owner, and the invalid tokens you supply, plus a
random token and each valid token with its last character altered, to be refused.
The redactor check verifies span bounds and `max_match`, and that streamed
redaction equals whole-buffer redaction at every two-chunk split of each sample.
`check_policy_validator` requires the policies you list as admitted to pass and the
refused ones to raise `SandboxCapabilityError`; `check_configuration_provider`
requires every listed name to load and an unknown name to raise `KeyError`;
`check_backend_resolver` requires the resolver to return one of the offered backends.

```python
from isolattice.testing import (
    ArtifactStoreCheck,
    AuthenticatorCheck,
    PlacementStrategyCheck,
    RedactorCheck,
    check_artifact_store,
    check_authenticator,
    check_placement_strategy,
    check_redactor,
)


async def test_my_store(tmp_path):
    await check_artifact_store(ArtifactStoreCheck(MyDatabaseStore(), tmp_path))


def test_my_placement():
    check_placement_strategy(PlacementStrategyCheck(MyZonePlacement()))


async def test_my_redactor():
    await check_redactor(RedactorCheck(MyTokenRedactor(), [b"token=tok_1234abcd"]))


async def test_my_authenticator():
    auth = MySignedTokenAuthenticator(key)
    valid = auth.issue("team-a", lifetime=300)
    await check_authenticator(
        AuthenticatorCheck(auth, {valid: "team-a"}, [auth.issue("team-a", lifetime=-1)])
    )
```

::: isolattice.testing.check_artifact_store

::: isolattice.testing.ArtifactStoreCheck

::: isolattice.testing.check_authenticator

::: isolattice.testing.AuthenticatorCheck

::: isolattice.testing.check_placement_strategy

::: isolattice.testing.PlacementStrategyCheck

::: isolattice.testing.check_redactor

::: isolattice.testing.RedactorCheck

::: isolattice.testing.check_policy_validator

::: isolattice.testing.PolicyValidatorCheck

::: isolattice.testing.check_backend_resolver

::: isolattice.testing.BackendResolverCheck

::: isolattice.testing.check_configuration_provider

::: isolattice.testing.ConfigurationProviderCheck

::: isolattice.testing.ConformanceError
