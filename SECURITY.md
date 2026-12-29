# Reporting a security issue

Email [support@zerolith.co](mailto:support@zerolith.co) with “Zerolith DB security” in the subject.
Please keep the details out of public issues, discussions and pull requests.

Include the revision, operating system, affected configuration, expected and observed
behavior, and a minimal example using synthetic data. Remove passwords, access keys,
connection strings and customer data from logs before sharing them.

Use disposable data for local evaluation. By default the SQL server
listens on IPv4 loopback and accepts administrator connections without TLS.
Keep it on a trusted machine and do not expose it through a proxy or port forward.
To accept remote clients, [configure TLS](docs/development.md#accept-remote-clients-over-tls).
