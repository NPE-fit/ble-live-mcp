# Contributing

## Requesting a new field definition

BLE Live field indexes (fitness data, meta data, equipment types) are a namespace shared by every
sensor and receiver. NPE assigns them, so a new definition goes through a request that NPE reviews
and approves.

First check which of these you need:

| You want to | Request needed | What to do |
|---|---|---|
| Send fields that already exist | No | Pick them from the field tables and put them in your own configuration |
| Send a private value only your receiver reads | No | Use the manufacturer-specific range: DFV 60 to 63, DFD 124 to 127 |
| Add a value any receiver can decode | Yes | Open a field request |

**To request a definition**, open a
[field request](https://github.com/NPE-fit/ble-live-mcp/issues/new?template=field-definition.yml).
The form asks for the name, what the value measures, its units, its size on the air, which
equipment sends it, and why the manufacturer-specific range does not fit.

What happens next:

1. The request is labeled `field-request` and assigned to an owner of the specification.
2. NPE reviews it in the issue. Expect questions about units, size and overlap with existing fields.
3. If approved, NPE assigns the index and adds the field to the specification.
4. The next release of this package carries the new definition, and the issue is closed with the
   index and the release that contains it.

Do not send a pull request that edits `src/ble_live/data/spec.json` or `spec_sections.json`. Those
files are generated from the specification's source with `scripts/extract_spec.py` and
`scripts/extract_sections.py`, so a hand edit is overwritten at the next extraction.

## Code changes

Bug fixes and improvements to the server, the codec, the tools and the documentation are welcome as
pull requests.

- Branch from `develop` as `feature/<name>` or `bugfix/<name>` and open the pull request into
  `develop`. `main` holds tagged releases only.
- Run `ruff check .`, `ruff format --check .` and `pytest` before pushing. CI runs the same on
  Python 3.11 to 3.13.
- Pull requests need one approving review. Changes under `src/ble_live/data/`, `scripts/` or
  `.github/` also need a review from an owner of the specification (see `.github/CODEOWNERS`).

Receiver quirks (`src/ble_live/data/quirks.json`) and golden frames (`data/vectors.json`) are
maintained here, not generated. A pull request that adds one should say how the behavior was
verified: the receiver's source, or a capture.

## License

This project is licensed under the [Apache License, Version 2.0](LICENSE). As that license states
in its section 5, a contribution you submit for inclusion is licensed under the same terms. Field
requests are proposals for the BLE Live specification, which NPE maintains and may incorporate
them into.
