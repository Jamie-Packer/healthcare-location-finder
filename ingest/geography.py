"""The public postcode projection covers Great Britain only."""

import duckdb

ONS_LICENCE = "https://www.ons.gov.uk/methodology/geography/licences"
POSTCODE_POLICY = "nspl-gb-1"
POSTCODE_COVERAGE = (
    "Northern Ireland NSPL postcode rows and their derived geography are excluded from public releases "
    "and recovery caches because the general reuse permission does not cover them. Register records, "
    "their supplied addresses, towns and postcodes, postcode search, and independently published "
    "country or source-area information remain available. NI lookup status is not attempted, "
    "rather than unmatched or terminated."
)


def public_postcodes(column="postcode_compact"):
    """Filter by the contributing postcode, regardless of the register's remit."""
    return f"not starts_with(upper(replace(coalesce({column}, ''), ' ', '')), 'BT')"


def write_public_postcodes(source, destination):
    """Reproject even an older recovery cache before publishing it again."""
    def literal(path):
        return "'" + path.as_posix().replace("'", "''") + "'"

    with duckdb.connect() as db:
        db.execute(f"copy (select * from read_parquet({literal(source)}) "
                   f"where {public_postcodes()}) to {literal(destination)} (format parquet)")
