- **A product named by hand is no longer looked up on every scan.** One that no
  database knows used to send four requests to the Open Food Facts family each
  time it was scanned — and with no internet, waited for all four to time out
  before it reached the list. It is now asked about once, and again only after
  a month.
- **Faster lookups.** The four databases are asked at the same time instead of
  one after another, so an unknown barcode costs the slowest answer rather than
  all four added up. When more than one knows a barcode, the order is the same
  as before.
- **"Not found" and "could not ask" are told apart.** When a database does not
  answer and none of the others knows the barcode, the card no longer asks for
  a name as if the product did not exist. The code waits, marked *Looking
  again*, and HomeBasket asks again by itself every 30 minutes until the
  databases answer. It can still be named by hand meanwhile.
- **Fewer writes to disk.** Scan counters are written together a little later
  instead of rewriting the whole dictionary on every scan — kinder to an SD
  card. Anything still waiting is written when Home Assistant stops or
  HomeBasket is reloaded.
- **Diagnostics.** Settings → Devices & services → HomeBasket → ⋮ → *Download
  diagnostics* gives what an issue report needs: settings, product counts, how
  the databases have been answering and the last scans, without your products'
  names.
