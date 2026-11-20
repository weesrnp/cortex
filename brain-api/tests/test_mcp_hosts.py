"""MCP_ALLOWED_HOSTS: lista de hosts aceitos pelo MCP HTTP (proteção contra DNS rebinding)."""
from src.mcp_server import seguranca_transporte


def test_sem_variavel_mantem_padrao_do_fastmcp():
    assert seguranca_transporte("") is None
    assert seguranca_transporte(" , ") is None


def test_lista_vira_hosts_e_origens():
    cfg = seguranca_transporte("127.0.0.1:*, 192.168.0.10:*")
    assert cfg.enable_dns_rebinding_protection is True
    assert cfg.allowed_hosts == ["127.0.0.1:*", "192.168.0.10:*"]
    assert cfg.allowed_origins == ["http://127.0.0.1:*", "http://192.168.0.10:*"]
