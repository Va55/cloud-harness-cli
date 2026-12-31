"""Regression tests for the security review fixes (v0.2.1).

Covers:
- read_only cannot fail open: `--account self`, org discovery (both
  business and global paths), and Account.read_only has no default.
- stale store entries (removed business / manual account) drop out.
- config rejects unknown keys (role_external_id typo) and bad discovery.
- config ~ expansion only applies to path fields.
- lambda_function rows redact Environment.Variables; MCP strips `raw`.
- IAM rotate_keys writes+verifies the secret before deactivating keys
  and rolls back the new key on write failure.
- scoped_ctx keeps MCP per-call context isolated per thread/context.
- console deep-links percent-encode resource ids.
- credential cache keys reject path traversal.
"""

import os
import stat
import threading
from unittest.mock import MagicMock

import pytest
import yaml

from harness_primitives.accounts import Account, AccountResolver
from harness_primitives.config import (
    AccountDefaults,
    AccountsConfig,
    BusinessConfig,
    HarnessConfig,
    ManualAccount,
    load_config,
)
from harness_store import database


def _store(tmp_path):
    conn = database.connect(tmp_path / "store.db")
    database.migrate(conn)
    return conn


def _sts_session(account="111111111111", arn="arn:aws:iam::111111111111:user/alice",
                 profile="cli-profile"):
    sess = MagicMock()
    sess.profile = profile
    sts = MagicMock()
    sts.get_caller_identity.return_value = {"Account": account, "Arn": arn}
    sess.get_sts_client.return_value = sts
    return sess


class _OrgSession:
    """Minimal Organizations fake session."""

    def __init__(self, accounts, profile="biz-profile"):
        self.profile = profile
        self._accounts = accounts

    def get_client(self, service, region=None):
        org = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [{"Accounts": self._accounts}]
        org.get_paginator.return_value = paginator
        org.list_parents.return_value = {"Parents": []}
        return org

    def get_sts_client(self):
        sts = MagicMock()
        sts.get_caller_identity.return_value = {
            "Account": "999999999999",
            "Arn": "arn:aws:iam::999999999999:user/me",
        }
        return sts


class TestReadOnlyNoFailOpen:
    def test_account_read_only_is_required(self):
        with pytest.raises(TypeError):
            Account(id="111111111111", name="x", ou_path=None, status="ACTIVE",
                    profile=None, role_arn=None, regions=None,
                    discovery_source="manual")  # no read_only -> TypeError

    def test_self_respects_defaults_read_only(self, tmp_path):
        cfg = HarnessConfig(accounts=AccountsConfig(
            discovery="manual",
            defaults=AccountDefaults(profile="cfg-profile", read_only=True),
            manual=[ManualAccount(id="111111111111", name="prod")],
        ))
        resolver = AccountResolver(cfg, _sts_session(profile="cli-profile"),
                                   _store(tmp_path))
        acct = resolver.resolve("self")
        assert acct.read_only is True

    def test_self_respects_business_read_only(self, tmp_path):
        cfg = HarnessConfig(accounts=AccountsConfig(
            discovery="manual",
            defaults=AccountDefaults(profile="cfg-profile"),
            businesses=[BusinessConfig(
                name="acme", profile="acme-profile", read_only=True,
                discovery="manual", accounts=[])],
        ))
        resolver = AccountResolver(cfg, _sts_session(), _store(tmp_path))
        resolver._biz_sessions["acme"] = _sts_session(profile="acme-profile")
        acct = resolver.resolve("self", business="acme")
        assert acct.read_only is True

    def test_self_uses_session_profile_for_execution(self, tmp_path):
        """--profile X --account self must execute with X's profile."""
        cfg = HarnessConfig(accounts=AccountsConfig(
            discovery="manual",
            defaults=AccountDefaults(profile="cfg-profile")),
        )
        resolver = AccountResolver(cfg, _sts_session(profile="cli-profile"),
                                   _store(tmp_path))
        acct = resolver.resolve("self")
        assert acct.profile == "cli-profile"

    def test_org_discovery_in_read_only_business(self, tmp_path):
        cfg = HarnessConfig(accounts=AccountsConfig(
            businesses=[BusinessConfig(
                name="acme", profile="acme-profile", read_only=True,
                discovery="organizations")],
        ))
        resolver = AccountResolver(cfg, _sts_session(), _store(tmp_path))
        resolver._session_for_business = lambda name: _OrgSession(
            [{"Id": "111111111111", "Name": "prod", "Status": "ACTIVE"}])
        accounts = resolver.discover()
        assert len(accounts) == 1
        assert accounts[0].read_only is True

    def test_org_discovery_global_defaults_read_only(self, tmp_path):
        cfg = HarnessConfig(accounts=AccountsConfig(
            discovery="organizations",
            defaults=AccountDefaults(read_only=True)))
        resolver = AccountResolver(cfg, _OrgSession(
            [{"Id": "111111111111", "Name": "prod", "Status": "ACTIVE"}]),
            _store(tmp_path))
        accounts = resolver.discover()
        assert accounts[0].read_only is True

    def test_first_resolve_on_empty_store_keeps_read_only(self, tmp_path):
        """H2: first command (empty store) must not see read_only=False."""
        cfg = HarnessConfig(accounts=AccountsConfig(
            businesses=[BusinessConfig(
                name="acme", profile="acme-profile", read_only=True,
                discovery="organizations")],
        ))
        resolver = AccountResolver(cfg, _sts_session(), _store(tmp_path))
        resolver._session_for_business = lambda name: _OrgSession(
            [{"Id": "111111111111", "Name": "prod", "Status": "ACTIVE"}])
        acct = resolver.resolve("prod")
        assert acct.read_only is True
        # second call (store-backed) also stays locked
        assert resolver.resolve("prod").read_only is True


class TestStaleStore:
    def test_removed_business_account_drops_out(self, tmp_path):
        store = _store(tmp_path)
        cfg = HarnessConfig(accounts=AccountsConfig(
            discovery="manual",
            businesses=[BusinessConfig(
                name="acme", profile="acme-profile", discovery="manual",
                accounts=[ManualAccount(id="111111111111", name="prod")])],
        ))
        AccountResolver(cfg, MagicMock(), store).discover()
        assert [a.id for a in AccountResolver(cfg, MagicMock(), store)
                .resolve_all()] == ["111111111111"]

        # business removed from config -> stored account is out of scope
        cfg2 = HarnessConfig(accounts=AccountsConfig(discovery="manual"))
        assert AccountResolver(cfg2, MagicMock(), store).resolve_all() == []

    def test_removed_manual_account_drops_out(self, tmp_path):
        store = _store(tmp_path)
        cfg = HarnessConfig(accounts=AccountsConfig(
            discovery="manual",
            manual=[ManualAccount(id="111111111111", name="prod")]))
        AccountResolver(cfg, MagicMock(), store).discover()
        cfg2 = HarnessConfig(accounts=AccountsConfig(discovery="manual"))
        assert AccountResolver(cfg2, MagicMock(), store).resolve_all() == []


class TestStrictConfig:
    def test_unknown_key_rejected(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text(yaml.safe_dump({
            "accounts": {"defaults": {
                "profile": "x",
                "role_arn": "arn:aws:iam::{account_id}:role/R",
                "role_external_id": "harness-example"}}}))
        with pytest.raises(ValueError, match="Invalid config"):
            load_config(str(p))

    def test_bad_discovery_rejected(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text(yaml.safe_dump({
            "accounts": {"discovery": "organisatons"}}))
        with pytest.raises(ValueError, match="Invalid config"):
            load_config(str(p))

    def test_tilde_expanded_only_for_paths(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text(yaml.safe_dump({
            "inventory": {"sqlite_path": "~/inv.db"},
            "audit": {"sqlite_path": "~/aud.db"},
            "accounts": {"defaults": {
                "session_tags": {"note": "~not-a-path"}}},
        }))
        cfg = load_config(str(p))
        assert "~" not in str(cfg.inventory.sqlite_path)
        assert cfg.accounts.defaults.session_tags["note"] == "~not-a-path"


class TestSecretRedaction:
    def test_lambda_env_values_redacted_at_source(self):
        from harness_plugins.aws_lambda.plugin import LambdaPlugin
        fn = {"FunctionName": "fn", "Runtime": "python3.12",
              "Environment": {"Variables": {"DB_PASSWORD": "hunter2",
                                            "API_KEY": "secret"}}}
        row = LambdaPlugin._function_row(fn)
        variables = row["raw"]["Environment"]["Variables"]
        assert set(variables) == {"DB_PASSWORD", "API_KEY"}
        assert all(v == "***REDACTED***" for v in variables.values())
        # original API dict not mutated
        assert fn["Environment"]["Variables"]["DB_PASSWORD"] == "hunter2"

    def test_mcp_strip_raw(self):
        from harness_cli.mcp_server import _result_json
        from harness_primitives.output import PartialResult
        res = PartialResult(success={"a": [{"resource_id": "x",
                                            "raw": {"secret": "s"}}]})
        out = _result_json(res)
        row = out["success"]["a"][0]
        assert "raw" not in row
        assert row["resource_id"] == "x"


class TestRotateKeysOrdering:
    def _client(self):
        client = MagicMock()
        client.create_access_key.return_value = {"AccessKey": {
            "AccessKeyId": "AKIANEW", "SecretAccessKey": "NEWSECRET"}}
        client.list_access_keys.return_value = {"AccessKeyMetadata": [
            {"AccessKeyId": "AKIAOLD", "Status": "Active"}]}
        return client

    def test_write_failure_rolls_back_new_key(self, tmp_path):
        from harness_plugins.iam.plugin import IAMPlugin
        session = MagicMock()
        client = self._client()
        session.get_client.return_value = client
        existing = tmp_path / "exists.secret"
        existing.write_text("occupied")
        with pytest.raises(FileExistsError):
            IAMPlugin().rotate_keys(session, "alice",
                                    secret_output_file=str(existing))
        # new key deleted, old key never deactivated
        client.delete_access_key.assert_called_once_with(
            UserName="alice", AccessKeyId="AKIANEW")
        client.update_access_key.assert_not_called()

    def test_secret_written_before_deactivation(self, tmp_path):
        from harness_plugins.iam.plugin import IAMPlugin
        session = MagicMock()
        client = self._client()
        session.get_client.return_value = client
        events = []
        client.update_access_key.side_effect = (
            lambda **kw: events.append("deactivate"))
        target = tmp_path / "new.secret"
        # verify the file exists on disk when deactivation happens
        orig_update = client.update_access_key.side_effect

        def check_file(**kw):
            assert target.read_text() == "NEWSECRET"
            orig_update(**kw)
        client.update_access_key.side_effect = check_file

        out = IAMPlugin().rotate_keys(session, "alice",
                                      secret_output_file=str(target))
        assert out["new_access_key"] == "AKIANEW"
        assert target.read_text() == "NEWSECRET"
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
        client.update_access_key.assert_called_once_with(
            UserName="alice", AccessKeyId="AKIAOLD", Status="Inactive")
        client.delete_access_key.assert_not_called()


class TestScopedContext:
    def test_scoped_ctx_does_not_mutate_global(self):
        import harness_cli.main as cli_main
        snapshot = dict(cli_main._CTX)
        with cli_main.scoped_ctx(account="a", business="b"):
            assert cli_main.get_ctx()["account"] == "a"
            assert cli_main.get_ctx()["business"] == "b"
        assert cli_main._CTX == snapshot
        assert cli_main.get_ctx().get("account") is None

    def test_scoped_ctx_isolated_across_threads(self):
        import harness_cli.main as cli_main
        barrier = threading.Barrier(2)
        seen = {}

        def worker(name):
            with cli_main.scoped_ctx(account=name):
                barrier.wait(timeout=5)
                seen[name] = cli_main.get_ctx().get("account")

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert seen == {"a": "a", "b": "b"}


class TestMiscHardening:
    def test_console_url_encodes_resource_id(self):
        from harness_cli.deeplinks import build_console_url
        url = build_console_url("s3", "bucket?x=1#frag")
        assert "?x=1" not in url
        assert "#frag" not in url
        assert "bucket%3Fx%3D1%23frag" in url

    def test_credential_cache_rejects_traversal(self):
        from harness_primitives.credentials import CredentialCache
        cache = CredentialCache()
        for bad in ("../escape", "a/b", "", "a\\b"):
            with pytest.raises(ValueError):
                cache.get(bad)

    def test_ask_lambda_name_cannot_start_with_dash(self):
        from harness_cli.ask import route
        res = route("invoke function -x")
        assert res.missing_arg is not None
