"""EDI gateway: collects queued filings from the FTZ Control app, wraps them in the ABI batch envelope with the client's own credentials,
sends them through a transport and reports the answers back. Separate from the app on purpose (see EDI_GATEWAY.md): a CBP or service-center
change touches only this package. Standard library only."""
__version__ = "0.1.0"
