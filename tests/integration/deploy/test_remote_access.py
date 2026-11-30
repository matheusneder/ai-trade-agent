"""Grafana and SigNoz over HTTPS through the Cloudflare tunnel (doc/oci-deployment.md, §10)."""

import re

from tests.support.logs import compose_config

PUBLIC_GRAFANA = "https://grafana.example.com/"


def test_cloudflare_tunnel_is_off_by_default_and_publishes_no_port() -> None:
    """Off, no container runs. On, the tunnel reaches both UIs by name on the compose networks
    and publishes nothing on the host: every published port stays on 127.0.0.1."""
    off = compose_config(CLOUDFLARE_TUNNEL="", GRAFANA_ROOT_URL="")["services"]
    on = compose_config(
        CLOUDFLARE_TUNNEL="1", CLOUDFLARE_TUNNEL_TOKEN="secret", GRAFANA_ROOT_URL=PUBLIC_GRAFANA
    )["services"]
    assert [s["cloudflared"]["deploy"]["replicas"] for s in (off, on)] == [0, 1]
    tunnel = on["cloudflared"]
    assert re.fullmatch(r"cloudflare/cloudflared:\d{4}\.\d+\.\d+", tunnel["image"])  # pinned
    assert "ports" not in tunnel
    assert tunnel["environment"]["TUNNEL_TOKEN"] == "secret"
    # no token in the command, which docker ps shows; no self-update inside the container
    assert tunnel["command"] == ["tunnel", "--no-autoupdate", "run"]
    assert set(tunnel["networks"]) == {"default", "signoz-network"}
    assert "default" in on["grafana"]["networks"]
    assert "signoz-network" in on["signoz-signoz-0"]["networks"]
    roots = [s["grafana"]["environment"]["GF_SERVER_ROOT_URL"] for s in (off, on)]
    assert roots == ["http://localhost:3000/", PUBLIC_GRAFANA]  # off: Grafana's own default
