import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from java_artifact_guard import IMPORTS_FILE, main  # noqa: E402

POM = """<project><build><plugins>
<plugin><groupId>org.jacoco</groupId><artifactId>jacoco-maven-plugin</artifactId>
<executions><execution><goals><goal>prepare-agent</goal></goals></execution>
<execution><goals><goal>report</goal></goals></execution></executions></plugin>
</plugins></build></project>"""

AUTOCONFIG = """package com.acme.lib.autoconfigure;

@AutoConfiguration
@Import(ExtraConfiguration.class)
public class LibAutoConfiguration {
  @Bean
  @ConditionalOnMissingBean
  public OrderService orderService() {
    return new OrderService();
  }
}
"""

EXTRA = """package com.acme.lib.autoconfigure;

public class ExtraConfiguration {
  @Bean
  @ConditionalOnMissingBean
  public PaymentPort paymentPort() {
    return new PaymentService();
  }
}
"""


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _library(root: Path) -> None:
    _write(root, "pom.xml", POM)
    _write(root, "README.md", "# lib")
    _write(root, "contract.md", "OrderService and PaymentService")
    _write(root, IMPORTS_FILE, "com.acme.lib.autoconfigure.LibAutoConfiguration\n")
    base = "src/main/java/com/acme/lib"
    _write(root, f"{base}/autoconfigure/LibAutoConfiguration.java", AUTOCONFIG)
    _write(root, f"{base}/autoconfigure/ExtraConfiguration.java", EXTRA)
    _write(root, f"{base}/order/OrderService.java", "package com.acme.lib.order;\npublic class OrderService {}\n")
    _write(root, f"{base}/pay/PaymentService.java", "package com.acme.lib.pay;\npublic class PaymentService implements PaymentPort {}\n")
    _write(root, f"{base}/pay/AbstractService.java", "package com.acme.lib.pay;\npublic abstract class AbstractService {}\n")


ARGS = [
    "--required-file", "README.md", "--required-file", "contract.md",
    "--require-plugin", "jacoco-maven-plugin:prepare-agent,report", "--auto-configuration",
    "--autoconfig-package", "autoconfigure", "--register-suffix", "Service", "--document-in", "contract.md",
]


def test_compliant_library_passes(tmp_path: Path, capsys) -> None:
    _library(tmp_path)
    assert main(["--root", str(tmp_path), *ARGS]) == 0
    assert "OK" in capsys.readouterr().out


def test_missing_docs_and_plugin_goals(tmp_path: Path, capsys) -> None:
    _library(tmp_path)
    (tmp_path / "contract.md").unlink()
    _write(tmp_path, "pom.xml", POM.replace("<goal>report</goal>", ""))
    assert main(["--root", str(tmp_path), "--required-file", "contract.md", "--require-plugin", "jacoco-maven-plugin:prepare-agent,report"]) == 1
    out = capsys.readouterr().out
    assert "REQUIRED_FILE contract.md" in out
    assert "MISSING_PLUGIN" in out and "report" in out


def test_auto_configuration_contract_violations(tmp_path: Path, capsys) -> None:
    _library(tmp_path)
    base = "src/main/java/com/acme/lib"
    _write(tmp_path, f"{base}/mail/MailService.java", "package com.acme.lib.mail;\npublic class MailService {}\n")
    _write(tmp_path, f"{base}/config/StrayConfiguration.java",
           "package com.acme.lib.config;\npublic class StrayConfiguration {\n  @Bean\n  public Clock clock() { return null; }\n}\n")
    _write(tmp_path, f"{base}/web/Scanned.java", "package com.acme.lib.web;\n// @Service in a comment is ignored\n@Component\npublic class Scanned {}\n")
    assert main(["--root", str(tmp_path), *ARGS]) == 1
    out = capsys.readouterr().out
    assert "UNREGISTERED_BEAN" in out and "MailService" in out
    assert "UNDOCUMENTED_BEAN" in out
    assert "BEAN_OUTSIDE_AUTOCONFIG" in out and "StrayConfiguration" in out
    assert "COMPONENT_SCAN" in out and out.count("COMPONENT_SCAN") == 1
    assert "BEAN_NOT_OVERRIDABLE" in out
    assert "AbstractService" not in out


def test_beans_must_be_overridable_and_in_named_package(tmp_path: Path, capsys) -> None:
    _library(tmp_path)
    path = tmp_path / "src/main/java/com/acme/lib/autoconfigure/LibAutoConfiguration.java"
    path.write_text(AUTOCONFIG.replace("  @ConditionalOnMissingBean\n", "").replace("lib.autoconfigure", "lib.config"), encoding="utf-8")
    _write(tmp_path, IMPORTS_FILE, "com.acme.lib.config.LibAutoConfiguration\n")
    assert main(["--root", str(tmp_path), *ARGS]) == 1
    out = capsys.readouterr().out
    assert "BEAN_NOT_OVERRIDABLE" in out
    assert "AUTOCONFIG_PACKAGE" in out


def test_missing_imports_file(tmp_path: Path, capsys) -> None:
    _library(tmp_path)
    (tmp_path / IMPORTS_FILE).unlink()
    assert main(["--root", str(tmp_path), "--auto-configuration"]) == 1
    assert "AUTOCONFIG_IMPORTS" in capsys.readouterr().out


def test_library_without_beans_needs_no_auto_configuration(tmp_path: Path, capsys) -> None:
    _write(tmp_path, "src/main/java/com/acme/util/Strings.java", "package com.acme.util;\npublic final class Strings {}\n")
    assert main(["--root", str(tmp_path), "--auto-configuration", "--register-suffix", "Service"]) == 0
    _write(tmp_path, "src/main/java/com/acme/util/TextService.java", "package com.acme.util;\npublic class TextService {}\n")
    assert main(["--root", str(tmp_path), "--auto-configuration", "--register-suffix", "Service"]) == 1
    out = capsys.readouterr().out
    assert "AUTOCONFIG_IMPORTS" in out and "UNREGISTERED_BEAN" in out
