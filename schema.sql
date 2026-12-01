-- Internship Task 3. Applied automatically on startup by web_service.py (idempotent).
-- videos stays as Internship Task 1 created it.

CREATE TABLE IF NOT EXISTS companies (
    id                  SERIAL PRIMARY KEY,
    company_name        TEXT NOT NULL UNIQUE,
    language            TEXT,
    country             TEXT,
    postcode            TEXT,
    city                TEXT,
    street              TEXT,
    house_no            TEXT,
    web                 TEXT,            -- company home page URL
    status              INTEGER,         -- NULL = imported, not yet processed
    impressum_url       TEXT,            -- resolved Impressum/Imprint URL
    legal_name          TEXT,            -- extracted company name
    postal_address      TEXT,            -- extracted postal address, one line
    handelsregister     TEXT,            -- trade registry number (HRB/HRA)
    vat_number          TEXT,            -- VAT id (USt-IdNr., DE...)
    phone               TEXT,
    email               TEXT,
    responsible_person  TEXT,            -- Geschäftsführer / responsible editor
    raw_json            JSONB,           -- full structured model response
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- status:  NULL pending
--          0 OK
--          1 NO_IMPRESSUM_LINK_FOUND
--          2 PARSING_FAILED
--          3 ADDRESS_INCOMPLETE
--          4 ERROR
--          5 NO_WEBSITE
