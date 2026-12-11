import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.deployment import process_admin_verification as processor


ROOT = Path(__file__).resolve().parents[1]
ADMIN_SCRIPT = ROOT / "scripts" / "deployment" / "verify-rollback-readiness-admin.ps1"
POWERSHELL = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def test_powershell_syntax():
    powershell = str(POWERSHELL)
    if not Path(powershell).is_file():
        pytest.skip("Windows PowerShell 5.1 unavailable")
    escaped = str(ADMIN_SCRIPT).replace("'", "''")
    command = (
        "$t=$null;$e=$null;"
        f"[System.Management.Automation.Language.Parser]::ParseFile('{escaped}',[ref]$t,[ref]$e)|Out-Null;"
        "if($e.Count){$e|ForEach-Object{$_.Message};exit 1};"
        "'PowerShell syntax: PASS'"
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert "PowerShell syntax: PASS" in completed.stdout


def test_admin_script_has_no_privileged_file_output_or_database_execution():
    source = ADMIN_SCRIPT.read_text(encoding="utf-8")
    forbidden = (
        "ReportPath", "WriteAllText", "Remove-Item", "New-Item", "Set-Content", "Add-Content",
        "Set-Acl", "Start-Process", "Invoke-WebRequest", "Invoke-RestMethod", "sqlite3",
        "secedit.exe", "AppEnvironmentExtra", "GRAPH_CLIENT_SECRET", "Get-LocalUser",
    )
    for token in forbidden:
        assert token not in source
    assert "C:\\ProgramData\\AvemelAdminVerification" in source
    assert "C:\\ProgramData\\AvemelTaskTracker\\config.yaml" not in source
    assert "C:\\Apps\\AvemelTaskTracker\\data\\tracker.db" not in source
    assert "-NoProfile" not in source  # required and documented in the operator procedure
    assert "& $Python" not in source and "& $secedit" not in source


def test_report_writer_rejects_unc_traversal_and_existing_files(tmp_path):
    report_root = tmp_path / "reports"
    report_root.mkdir()
    name = "admin-verification-20261208-120000.json"
    clean = processor.sanitize({"schema_version": 1, "checks": []})
    with pytest.raises(ValueError, match="report_name_rejected"):
        processor.write_new_report(clean, report_root, "..\\outside.json")
    with pytest.raises(ValueError, match="report_name_rejected"):
        processor.write_new_report(clean, report_root, r"\\server\share\report.json")
    written = processor.write_new_report(clean, report_root, name)
    assert written.read_text(encoding="utf-8").find('"release_authorized": false') >= 0
    with pytest.raises(FileExistsError, match="report_already_exists"):
        processor.write_new_report(clean, report_root, name)
    with pytest.raises(ValueError, match="reports_root_traversal_rejected"):
        processor.safe_reports_root(report_root / ".." / "outside")


def test_report_processor_cli_has_no_arbitrary_output_option(tmp_path):
    target = tmp_path / "outside.json"
    result = subprocess.run(
        [sys.executable, str(Path(processor.__file__)), "--output", str(target)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert not target.exists()


def test_report_root_reparse_point_rejected(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    junction = tmp_path / "reports-link"
    result = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        pytest.skip(f"Windows junction fixture unavailable: exit={result.returncode}")
    with pytest.raises(ValueError, match="reports_root_reparse_rejected"):
        processor.safe_reports_root(junction)


def test_missing_evidence_and_invalid_status_cannot_pass_readiness():
    report = processor.sanitize({"schema_version": 1, "checks": []})
    assert report["overall_readiness_status"] == "BLOCKED"
    checks = [{"id": key, "status": "PASS"} for key in processor.MANDATORY_READINESS]
    checks[0]["status"] = "NOT TESTED"
    assert processor.aggregate(checks) == "BLOCKED"
    checks[0]["status"] = "PREVIOUSLY VERIFIED"
    assert processor.aggregate(checks) == "BLOCKED"
    checks[0]["status"] = "FAIL"
    assert processor.aggregate(checks) == "FAIL"


def test_access_denied_and_incomplete_evidence_never_pass():
    raw = {
        "schema_version": 1,
        "checks": [{"id": "checkpoint_manifest_fingerprint", "status": "PASS", "evidence_code": "access_denied"}],
    }
    clean = processor.sanitize(raw)
    check = next(row for row in clean["checks"] if row["id"] == "checkpoint_manifest_fingerprint")
    assert check["status"] == "BLOCKED"
    raw["checks"] = [{"id": "checkpoint_manifest_fingerprint", "status": "FAIL", "evidence_code": "manifest_matches"}]
    clean = processor.sanitize(raw)
    check = next(row for row in clean["checks"] if row["id"] == "checkpoint_manifest_fingerprint")
    assert check["status"] == "FAIL"
    assert clean["overall_readiness_status"] == "FAIL"


def test_untrusted_staging_directory_and_reparse_policy():
    trusted_rules = [
        {"identity": "S-1-5-18", "rights": "FullControl", "type": "Allow"},
        {"identity": "S-1-5-32-544", "rights": "FullControl", "type": "Allow"},
    ]
    assert processor.staging_acl_is_trusted("S-1-5-32-544", True, trusted_rules)
    untrusted = trusted_rules + [{"identity": "S-1-5-11", "rights": "Modify", "type": "Allow"}]
    assert not processor.staging_acl_is_trusted("S-1-5-32-544", True, untrusted)
    assert not processor.staging_acl_is_trusted("S-1-5-32-544", False, trusted_rules)


def test_sensitive_values_and_unexpected_paths_are_dropped():
    secret = "synthetic-never-emit-secret-9f37"
    raw = {
        "schema_version": 1,
        "checks": [{
            "id": "production_configuration", "status": "PASS", "evidence_code": "manifest_matches",
            "source": "OBSERVED", "account": "Employee Name", "database_path": r"\\server\share\staff.db",
            "secret": secret,
        }],
        "config_path": r"C:\outside\config.yaml", "staff": [{"name": "Employee Name"}],
    }
    output = json.dumps(processor.sanitize(raw))
    assert secret not in output
    assert "Employee Name" not in output
    assert "database_path" not in output
    assert "config_path" not in output
    assert "staff" not in output


def test_duplicate_check_and_invalid_fingerprint_status_block():
    clean = processor.sanitize({
        "schema_version": 1,
        "checks": [
            {"id": "checkpoint_manifest_fingerprint", "status": "PASS", "evidence_code": "manifest_matches"},
            {"id": "checkpoint_manifest_fingerprint", "status": "FAIL", "evidence_code": "manifest_matches"},
        ],
    })
    check = next(row for row in clean["checks"] if row["id"] == "checkpoint_manifest_fingerprint")
    assert check["status"] == "BLOCKED"
    assert clean["overall_readiness_status"] == "BLOCKED"


def test_provenance_and_acl_evidence_cannot_be_mislabeled_as_pass():
    clean = processor.sanitize({
        "schema_version": 1,
        "checks": [
            {"id": "database_recovery_comparison", "status": "PASS", "evidence_code": "prior_admin_evidence", "source": "OPERATOR_SUPPLIED_20261208"},
            {"id": "known_write_grants", "status": "PASS", "evidence_code": "acl_write_grant_found", "source": "OBSERVED"},
        ],
    })
    statuses = {row["id"]: row["status"] for row in clean["checks"]}
    assert statuses["database_recovery_comparison"] == "BLOCKED"
    assert statuses["known_write_grants"] == "BLOCKED"


def test_untrusted_staging_acl_policy_is_in_admin_policy_functions(tmp_path):
    source = ADMIN_SCRIPT.read_text(encoding="utf-8")
    assert "function Test-RestrictedAclSnapshot" in source
    assert "StageRootCheck" in source
    assert "S-1-5-32-544" in source and "S-1-5-18" in source
    assert "function Test-NoReparseComponents" in source


def test_runtime_substitution_dependencies_are_restricted():
    source = ADMIN_SCRIPT.read_text(encoding="utf-8")
    assert "SystemDirectory,'WindowsPowerShell\\v1.0'" in source
    assert "$env:PSModulePath = [IO.Path]::Combine($PSHOME,'Modules')" in source
    assert "System.Management.ManagementObjectSearcher" in source
    assert "Get-ScheduledTask" in source
    assert "Schedule.Service" not in source
    assert "Import-Module" not in source
    assert "PATH" not in source
    assert "function Test-NoReparseComponents" in source
    assert "FileAttributes]::ReparsePoint" in source
