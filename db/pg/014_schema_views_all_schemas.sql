-- Schema-shape views cover all five schemas (resume, tracker, jobs, control, reporting), not just resume.
-- They let a person or an AI see the database's shape in one query: SELECT * FROM resume.vw_schema.
-- Columns keep their old names and order; vw_schema_columns and vw_schema_nullable gain table_schema
-- as their LAST column (CREATE OR REPLACE VIEW can only add columns at the end). Safe to re-run.
-- The views still live in schema resume. Unqualified names resolve via the database search_path (015).
CREATE SCHEMA IF NOT EXISTS resume;  -- a fresh test database has no resume schema yet
SET search_path = resume, public;

CREATE OR REPLACE VIEW resume.vw_schema AS
SELECT c.table_schema,
    c.table_name,
        CASE
            WHEN t.table_type::text = 'BASE TABLE'::text THEN 'table'::character varying
            WHEN t.table_type::text = 'VIEW'::text THEN 'view'::character varying
            ELSE t.table_type::character varying
        END AS object_type,
    c.column_name,
    c.ordinal_position,
    c.data_type,
    c.character_maximum_length,
    c.numeric_precision,
    c.numeric_scale,
    c.is_nullable,
    c.column_default,
        CASE
            WHEN pk.column_name IS NOT NULL THEN 'PRIMARY KEY'::text
            WHEN fk.column_name IS NOT NULL THEN 'FOREIGN KEY'::text
            WHEN uq.column_name IS NOT NULL THEN 'UNIQUE'::text
            ELSE NULL::text
        END AS constraint_type,
    fk.foreign_table_name,
    fk.foreign_column_name,
    pgd.description AS column_description,
        CASE
            WHEN c.data_type::text = ANY (ARRAY['integer'::character varying::text, 'bigint'::character varying::text, 'smallint'::character varying::text, 'numeric'::character varying::text, 'real'::character varying::text, 'double precision'::character varying::text]) THEN 'numeric'::text
            WHEN c.data_type::text = ANY (ARRAY['character varying'::character varying::text, 'character'::character varying::text, 'text'::character varying::text]) THEN 'text'::text
            WHEN c.data_type::text = ANY (ARRAY['timestamp without time zone'::character varying::text, 'timestamp with time zone'::character varying::text, 'date'::character varying::text, 'time'::character varying::text]) THEN 'temporal'::text
            WHEN c.data_type::text = 'boolean'::text THEN 'boolean'::text
            WHEN c.data_type::text = ANY (ARRAY['jsonb'::character varying::text, 'json'::character varying::text]) THEN 'json'::text
            WHEN c.data_type::text = 'ARRAY'::text THEN 'array'::text
            WHEN c.data_type::text = 'uuid'::text THEN 'uuid'::text
            ELSE 'other'::text
        END AS data_type_category
   FROM information_schema.columns c
     JOIN information_schema.tables t ON c.table_schema::name = t.table_schema::name AND c.table_name::name = t.table_name::name
     LEFT JOIN pg_statio_all_tables st ON c.table_schema::name = st.schemaname AND c.table_name::name = st.relname
     LEFT JOIN pg_description pgd ON pgd.objoid = st.relid AND pgd.objsubid = c.ordinal_position::integer
     LEFT JOIN ( SELECT kcu.table_schema,
            kcu.table_name,
            kcu.column_name
           FROM information_schema.table_constraints tc
             JOIN information_schema.key_column_usage kcu ON tc.constraint_name::name = kcu.constraint_name::name AND tc.table_schema::name = kcu.table_schema::name
          WHERE tc.constraint_type::text = 'PRIMARY KEY'::text) pk ON c.table_schema::name = pk.table_schema::name AND c.table_name::name = pk.table_name::name AND c.column_name::name = pk.column_name::name
     LEFT JOIN ( SELECT kcu.table_schema,
            kcu.table_name,
            kcu.column_name,
            ccu.table_name AS foreign_table_name,
            ccu.column_name AS foreign_column_name
           FROM information_schema.table_constraints tc
             JOIN information_schema.key_column_usage kcu ON tc.constraint_name::name = kcu.constraint_name::name AND tc.table_schema::name = kcu.table_schema::name
             JOIN information_schema.constraint_column_usage ccu ON ccu.constraint_name::name = tc.constraint_name::name AND ccu.table_schema::name = tc.table_schema::name
          WHERE tc.constraint_type::text = 'FOREIGN KEY'::text) fk ON c.table_schema::name = fk.table_schema::name AND c.table_name::name = fk.table_name::name AND c.column_name::name = fk.column_name::name
     LEFT JOIN ( SELECT kcu.table_schema,
            kcu.table_name,
            kcu.column_name
           FROM information_schema.table_constraints tc
             JOIN information_schema.key_column_usage kcu ON tc.constraint_name::name = kcu.constraint_name::name AND tc.table_schema::name = kcu.table_schema::name
          WHERE tc.constraint_type::text = 'UNIQUE'::text) uq ON c.table_schema::name = uq.table_schema::name AND c.table_name::name = uq.table_name::name AND c.column_name::name = uq.column_name::name
  WHERE c.table_schema::name = ANY (ARRAY['resume'::name, 'tracker'::name, 'jobs'::name, 'control'::name, 'reporting'::name])
  ORDER BY c.table_schema, t.table_type, c.table_name, c.ordinal_position;

CREATE OR REPLACE VIEW resume.vw_schema_columns AS
 SELECT table_name,
    column_name,
    data_type,
    column_default,
    table_schema
   FROM vw_schema
  WHERE column_default IS NOT NULL
  ORDER BY table_schema, table_name, ordinal_position;

CREATE OR REPLACE VIEW resume.vw_schema_constraints AS
SELECT tc.table_schema,
    tc.table_name,
    tc.constraint_name,
    tc.constraint_type,
    string_agg(kcu.column_name::text, ', '::text ORDER BY kcu.ordinal_position) AS columns,
    ccu.table_name AS foreign_table,
    ccu.column_name AS foreign_column
   FROM information_schema.table_constraints tc
     LEFT JOIN information_schema.key_column_usage kcu ON tc.constraint_name::name = kcu.constraint_name::name AND tc.table_schema::name = kcu.table_schema::name
     LEFT JOIN information_schema.constraint_column_usage ccu ON tc.constraint_name::name = ccu.constraint_name::name AND tc.table_schema::name = ccu.table_schema::name
  WHERE tc.table_schema::name = ANY (ARRAY['resume'::name, 'tracker'::name, 'jobs'::name, 'control'::name, 'reporting'::name])
  GROUP BY tc.table_schema, tc.table_name, tc.constraint_name, tc.constraint_type, ccu.table_name, ccu.column_name
  ORDER BY tc.table_schema, tc.table_name, tc.constraint_type;

CREATE OR REPLACE VIEW resume.vw_schema_indexes AS
SELECT schemaname AS table_schema,
    tablename AS table_name,
    indexname AS index_name,
    indexdef AS index_definition
   FROM pg_indexes
  WHERE schemaname = ANY (ARRAY['resume'::name, 'tracker'::name, 'jobs'::name, 'control'::name, 'reporting'::name])
  ORDER BY schemaname, tablename, indexname;

CREATE OR REPLACE VIEW resume.vw_schema_indices AS
SELECT schemaname,
    tablename,
    indexname,
    indexdef
   FROM pg_indexes
  WHERE schemaname = ANY (ARRAY['resume'::name, 'tracker'::name, 'jobs'::name, 'control'::name, 'reporting'::name])
  ORDER BY schemaname, tablename, indexname;

CREATE OR REPLACE VIEW resume.vw_schema_nullable AS
 SELECT table_name,
    count(*) FILTER (WHERE is_nullable::text = 'YES'::text) AS nullable_columns,
    count(*) FILTER (WHERE is_nullable::text = 'NO'::text) AS required_columns,
    table_schema
   FROM vw_schema
  WHERE object_type::text = 'table'::text
  GROUP BY table_schema, table_name
  ORDER BY table_schema, table_name;

CREATE OR REPLACE VIEW resume.vw_schema_sizes AS
SELECT schemaname AS table_schema,
    tablename AS table_name,
    pg_size_pretty(pg_total_relation_size(format('%I.%I', schemaname, tablename)::regclass)) AS total_size,
    pg_size_pretty(pg_relation_size(format('%I.%I', schemaname, tablename)::regclass)) AS table_size,
    pg_size_pretty(pg_total_relation_size(format('%I.%I', schemaname, tablename)::regclass) - pg_relation_size(format('%I.%I', schemaname, tablename)::regclass)) AS indexes_size
   FROM pg_tables
  WHERE schemaname = ANY (ARRAY['resume'::name, 'tracker'::name, 'jobs'::name, 'control'::name, 'reporting'::name])
  ORDER BY (pg_total_relation_size(format('%I.%I', schemaname, tablename)::regclass)) DESC;

COMMENT ON VIEW resume.vw_schema IS 'Every column of every table and view in the five jobsearch schemas, with type, default, key and description.';
