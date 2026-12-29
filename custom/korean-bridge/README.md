# Korean metadata bridge

BookOrbit external metadata providers for YES24, YES24 eBook, Kyobo, Kyobo
eBook, Aladin, Aladin eBook, KOLIS-NET, Naver Series and RIDI.

Each source is served under its own path:

- `/yes24/`, `/yes24-ebook/`
- `/kyobo/`, `/kyobo-ebook/`
- `/aladin/`, `/aladin-ebook/`
- `/kolisnet/`
- `/naver-series/`
- `/ridi/`

Register each base URL separately in BookOrbit with private-address access
enabled. The service implements `/provider/info`, `/search` and
`/book/{providerId}` lookup. It sends the title, author and ISBN supplied by
BookOrbit to the selected public source; no account or API key is used.

Useful environment variables:

- `SEARCH_DEADLINE_SECONDS` (default `18`)
- `SEARCH_CACHE_TTL` (default `900`)
- `LOOKUP_CACHE_TTL` (default `86400`)
- `LOG_LEVEL` (default `INFO`)

Run tests with:

```bash
python -m unittest discover -s tests -v
```
