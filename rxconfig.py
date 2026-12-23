import reflex as rx
import os
import secrets


proxy_content = os.environ.get("PROXY_CONTENT", "TRUE").upper() == "TRUE"
socks5 = os.environ.get("SOCKS5", "")
cdp_host = os.environ.get("CDP_HOST", "http://cloakbrowser:9222")
os.environ["REFLEX_SECRET_KEY"] = secrets.token_hex(32)

print(f"PROXY_CONTENT: {proxy_content}\nSOCKS5: {socks5}")

config = rx.Config(
    app_name="StepDaddyLiveHD",
    proxy_content=proxy_content,
    cdp_host = cdp_host,
    telemetry_enabled=False,
    socks5=socks5,
    show_built_with_reflex=False,
    plugins=[
        rx.plugins.SitemapPlugin(),
        rx.plugins.TailwindV4Plugin(),
        rx.plugins.RadixThemesPlugin(theme=rx.theme(appearance="dark", accent_color="red")),
    ],
)
