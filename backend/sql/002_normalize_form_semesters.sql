-- Apply before deploying the numeric semester filters.
-- Keep the old scalar column readable by earlier API deployments.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE public.forms
    ADD COLUMN IF NOT EXISTS semester_source TEXT,
    ADD COLUMN IF NOT EXISTS semesters SMALLINT[] NOT NULL DEFAULT '{}';

CREATE OR REPLACE FUNCTION public.parse_form_semesters(label TEXT)
RETURNS SMALLINT[]
LANGUAGE SQL IMMUTABLE
SET search_path = pg_catalog
AS $$
    WITH tokens AS (
        SELECT regexp_match(
            btrim(part),
            '^(?:(?:semester|sem)[[:space:].-]*)?(0*[1-9][0-9]?)(?:(?:st|nd|rd|th)?[[:space:].-]*(?:semester|sem))?$'
        ) AS matched
        FROM regexp_split_to_table(
            replace(replace(replace(replace(lower(coalesce(label, '')), '‐', '-'), '‑', '-'), '–', '-'), '—', '-'),
            '[[:space:]]*(?:[,/&+;]|\mand\M)[[:space:]]*'
        ) AS parts(part)
    ), numbers AS (
        SELECT matched[1]::SMALLINT AS number FROM tokens
    )
    SELECT CASE WHEN count(*) = count(number)
        THEN coalesce(array_agg(DISTINCT number ORDER BY number), '{}'::SMALLINT[])
        ELSE '{}'::SMALLINT[]
    END
    FROM numbers;
$$;

CREATE OR REPLACE FUNCTION public.normalize_form_semesters()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.semester IS NOT DISTINCT FROM OLD.semester AND OLD.semester_source IS NOT NULL THEN
        RETURN NEW;
    END IF;
    NEW.semester_source := NEW.semester;
    NEW.semesters := public.parse_form_semesters(NEW.semester_source);
    NEW.semester := CASE WHEN cardinality(NEW.semesters) = 1 THEN NEW.semesters[1]::TEXT ELSE '' END;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS normalize_form_semesters ON public.forms;
CREATE TRIGGER normalize_form_semesters
    BEFORE INSERT OR UPDATE OF semester ON public.forms
    FOR EACH ROW EXECUTE FUNCTION public.normalize_form_semesters();

-- The trigger copies the original label and stores individual semester numbers.
UPDATE public.forms SET semester = semester WHERE semester_source IS NULL;

COMMIT;
