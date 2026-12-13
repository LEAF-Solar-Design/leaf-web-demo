-- History belongs to the file. No separate tenant, clone or deletion lifecycle.
ALTER TABLE project_files
    ADD COLUMN IF NOT EXISTS plugin_history JSONB[] NOT NULL DEFAULT ARRAY[]::JSONB[];
