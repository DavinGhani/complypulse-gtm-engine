CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    clay_row_id TEXT UNIQUE NOT NULL,
    company_name TEXT NOT NULL,
    company_domain TEXT UNIQUE NOT NULL,
    fit_reason TEXT,
    signal_type TEXT NOT NULL,        -- 'Hiring', 'Funding_Expansion', 'Enterprise_Push'
    signal_date DATE,
    signal_source_url TEXT,
    why_now TEXT,
    priority_score INTEGER DEFAULT 0,
    review_status TEXT DEFAULT 'pending', -- 'pending', 'approved', 'rejected'
    hubspot_company_id TEXT,
    hubspot_deal_id TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS contacts (
    contact_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    contact_name TEXT NOT NULL,
    job_title TEXT,
    work_email TEXT UNIQUE NOT NULL,
    email_verification_status TEXT NOT NULL, -- 'verified', 'simulated_test', 'invalid'
    is_suppressed BOOLEAN DEFAULT 0,
    hubspot_contact_id TEXT,
    FOREIGN KEY (account_id) REFERENCES accounts(account_id)
);

CREATE TABLE IF NOT EXISTS outreach_events (
    event_id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL,
    sequence_step INTEGER NOT NULL,   -- 1 (Initial) atau 2 (Follow-up)
    event_type TEXT NOT NULL,         -- 'sent', 'bounced', 'opted_out', 'skipped_stopped'
    subject_line TEXT,
    event_timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (contact_id) REFERENCES contacts(contact_id)
);

CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,        -- Kunci deduplikasi webhook di Render & Lokal
    sender_email TEXT NOT NULL,
    received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS replies (
    reply_id TEXT PRIMARY KEY,
    event_id TEXT UNIQUE NOT NULL,
    contact_id TEXT NOT NULL,
    intent TEXT NOT NULL,             -- 'Positive', 'Objection', 'Out_of_Office', 'Unsubscribe'
    meeting_booked BOOLEAN DEFAULT 0,
    confidence_score REAL,
    summary TEXT,
    processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (contact_id) REFERENCES contacts(contact_id)
);
