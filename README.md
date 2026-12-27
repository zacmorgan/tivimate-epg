# Daily custom guide for TiviMate

[Use this XMLTV guide in TiviMate](https://raw.githubusercontent.com/zacmorgan/tivimate-epg/main/all-channels-epg.xml.gz).

The daily run is scheduled for **16:23 UTC (10:23 a.m. in Regina)**. GitHub may start it later. To refresh manually, open **Actions → Update custom TiviMate EPG → Run workflow** on `main`.

## How the guide is built

The updater selects the IDs in `custom-channels.json` from the US, Canadian, UK, Mexican, Argentine, German and Brazilian [regional feeds](https://iptv-epg.org/guides). Keep the country list in sync when adding stations.

The UK feed uses `uk` with `gb` as a backup. A&E Argentina accepts `a&e.ar` and still publishes `AandE.ar`. HBO 2 accepts `HBOHits.us` and tries a dedicated feed if neither regional ID is available. Existing West Coast and Warner Mexico time adjustments apply only to fresh source data.

## Programme details and catch-up

The guide keeps the show title on its own. An episode line such as **S08 E09 — Mrs. California** appears above the synopsis. The updater preserves the episode number without the `onscreen` attribute that some players append to the title.

To cover up to three days of catch-up, the daily build can prepend earlier listings from the last two available guide versions. It only uses completed programmes that end before or at the start of the newer schedule. Past guide entries alone do not guarantee the provider has a recording.

## What to check after a warning

- Read the coverage line in the run log. It counts fresh, reused and missing schedules separately.
- The updater retries transient failures and discards incomplete downloads. It can reuse unexpired listings from the last published guide for the same ID. Check the source ID or filename if a warning persists, as the saved schedules eventually run out.
- An isolated gap leaves the channel in the guide with no listings. If fewer than 99% of IDs have unexpired listings, no fresh schedules are found, or final validation fails, the existing guide stays in place and the run fails visibly.

To run the offline recovery tests from the repository root, use `python -m unittest -v test_update_custom_epg`.
