# Store lists: online stores as companies

Web search finds local storefronts well and online sellers poorly. A seller
with a big catalog who lists on eBay, Amazon or Walmart rarely ranks for a
phrase, but store-list services (Store Leads, BuiltWith, StoreCensus and
others) export every store on a platform with its product count, country and
installed apps. Filtered to large catalogs with a marketplace channel app, that
export is a list of the multichannel sellers web search misses.

```bash
sellbird import-stores stores.csv --min-products 250 --apps marketplace --country US --dry-run
sellbird import-stores stores.csv --min-products 250 --apps marketplace --country US
```

## What the file needs

A CSV with a header row. Only a domain (or website URL) column is required.
These are used when present, under the usual spellings:

| Field | Header spellings |
| --- | --- |
| domain | `domain`, `website`, `url`, `store url`, `merchant domain` |
| name | `name`, `store name`, `merchant name`, `company` |
| products | `products`, `product count`, `number of products`, `skus` |
| country | `country`, `country code` |
| state, city | `state`, `region`, `city` |
| apps | `apps`, `installed apps`, `technologies`, `sales channels`, `plugins` |
| platform | `platform`, `ecommerce platform` |

## Filters

- `--min-products N` keeps stores with at least N products. A row with no
  count is left out, since a catalog-size filter must not let unknown sizes
  through. 250 is a good place to start.
- `--apps marketplace` keeps stores whose apps cell names a marketplace or
  channel app: eBay, Amazon, Walmart, Etsy, TikTok, Whatnot, Mercari,
  Poshmark, Marketplace Connect, Codisto, CedCommerce, Sellbrite, Linnworks,
  ChannelAdvisor and similar (`sellbird/store_lists.py`, `MARKETPLACE_APPS`).
  A comma list (`--apps "ebay, walmart"`) names your own.
- `--country US` keeps stores in that country.

A filter whose column the file lacks is refused rather than ignored.

## What happens next

Each kept store becomes a company with the source `import:storelist`, unless
it is already in Companies, it isn't a business's own site, or it is on the
do-not-contact list. It then waits for prospecting like any company discovery
found: Sellbird reads its site, looks for the people who run it, and verifies
their addresses before anything is written. The import emails nobody.

How fast thousands of imported stores are worked through depends on your
prospecting limits and your Claude usage limits.

## Buying a list

Store-list services are paid, and CSV export is usually on a higher plan.
Sellbird never scrapes a store-list service or a marketplace for you: export
the list from your own account and import the file.
