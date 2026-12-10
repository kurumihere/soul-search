# soul-search

Source code of soul-search, a telegram bot for [Soulseek](https://www.slsknet.org/).

## Cover search proxy

Set `HTTPS_PROXY` in `bot.env` to route cover searches through a proxy. For a SOCKS5 proxy on the host, use `HTTPS_PROXY=socks5h://127.0.0.1:10808` with the port of your proxy.

## Tests

Install the dependencies from `requirements.txt`, then run:

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
```
