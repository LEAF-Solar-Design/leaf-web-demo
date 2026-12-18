SET lock_timeout = '5s';

-- Retain receipts across binding rotation, cancellation and org tombstoning.
CREATE TABLE IF NOT EXISTS studio_account_deletions (
    org_id uuid NOT NULL REFERENCES orgs(org_id),
    user_id uuid NOT NULL,
    key_digest text NOT NULL,
    input_digest text NOT NULL,
    purge_org boolean NOT NULL,
    status text NOT NULL DEFAULT 'scheduled'
        CHECK (status IN ('scheduled', 'cancelled', 'purging', 'purged')),
    created_at timestamptz NOT NULL DEFAULT now(),
    purge_after timestamptz NOT NULL DEFAULT now() + interval '30 days',
    PRIMARY KEY (org_id, user_id, key_digest)
);

CREATE UNIQUE INDEX IF NOT EXISTS studio_account_deletions_pending
    ON studio_account_deletions (org_id, user_id)
    WHERE status IN ('scheduled', 'purging');

-- offboard_org commits in stages. Serialize new membership with the final
-- eligibility check and prevent a late invite from joining a claimed org.
CREATE OR REPLACE FUNCTION studio_guard_purging_membership() RETURNS trigger AS $$
BEGIN
    PERFORM 1 FROM orgs WHERE org_id = NEW.platform_tenant_id FOR KEY SHARE;
    IF EXISTS (SELECT 1 FROM studio_account_deletions
               WHERE org_id = NEW.platform_tenant_id AND purge_org
                 AND status IN ('purging', 'purged')) THEN
        RAISE EXCEPTION 'account purge has started';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER studio_guard_purging_membership
        BEFORE INSERT OR UPDATE OF platform_tenant_id, platform_user_id, status, role
        ON identity_bindings FOR EACH ROW WHEN (NEW.status = 'active')
        EXECUTE FUNCTION studio_guard_purging_membership();
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
