-- Optional, client-reported display hint. Never a credential or a device grant.
ALTER TABLE branch_tool_run_receipts
    ADD COLUMN IF NOT EXISTS studio_device_code text
    CHECK (studio_device_code ~ '^[0-9a-f]{12}$');
