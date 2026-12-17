from __future__ import annotations

from pathlib import Path

import pytest

from service_monitor.catalog import CatalogError, load_services


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "services.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_a_service_with_defaults(tmp_path: Path) -> None:
    path = write(tmp_path, '[[services]]\nname = "API"\nurl = "https://api.example.com/health"\n')

    [service] = load_services(path)

    assert service.name == "API"
    assert str(service.url) == "https://api.example.com/health"
    assert service.method == "GET"
    assert service.expected_status == 200
    assert service.interval == 60
    assert service.timeout == 5.0


def test_loads_several_services_in_order(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        '[[services]]\nname = "A"\nurl = "https://a.example.com"\n\n'
        '[[services]]\nname = "B"\nurl = "https://b.example.com"\nmethod = "HEAD"\n',
    )

    services = load_services(path)

    assert [(s.name, s.method) for s in services] == [("A", "GET"), ("B", "HEAD")]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('name = "FTP"\nurl = "ftp://files.example.com"', "url"),
        ('name = "   "\nurl = "https://example.com"', "name"),
        ('name = "Slow"\nurl = "https://example.com"\ninterval = 10\ntimeout = 10', "timeout must"),
        ('name = "Busy"\nurl = "https://example.com"\ninterval = 1', "interval"),
        ('name = "Typo"\nurl = "https://example.com"\nintervall = 30', "intervall"),
        ('name = "Post"\nurl = "https://example.com"\nmethod = "POST"', "method"),
    ],
)
def test_rejects_an_invalid_service(tmp_path: Path, body: str, message: str) -> None:
    path = write(tmp_path, f"[[services]]\n{body}\n")

    with pytest.raises(CatalogError, match=message):
        load_services(path)


def test_rejects_duplicate_names(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        '[[services]]\nname = "API"\nurl = "https://a.example.com"\n\n'
        '[[services]]\nname = "API"\nurl = "https://b.example.com"\n',
    )

    with pytest.raises(CatalogError, match="duplicate service names: API"):
        load_services(path)


def test_accepts_a_file_without_services(tmp_path: Path) -> None:
    # Every service may be added from the dashboard instead.
    assert load_services(write(tmp_path, "# nothing here\n")) == []


def test_reports_invalid_toml(tmp_path: Path) -> None:
    with pytest.raises(CatalogError, match="not valid TOML"):
        load_services(write(tmp_path, "[[services]\n"))


def test_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(CatalogError, match="not found"):
        load_services(tmp_path / "missing.toml")
