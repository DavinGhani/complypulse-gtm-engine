-- 1. Overall Raw Funnel Counts
SELECT
    COUNT(DISTINCT a.account_id) AS unique_accounts,
    COUNT(DISTINCT CASE WHEN a.review_status = 'approved' THEN a.account_id END) AS approved_accounts,
    COUNT(DISTINCT CASE WHEN a.review_status = 'rejected' THEN a.account_id END) AS rejected_accounts,
    COUNT(DISTINCT CASE WHEN a.review_status = 'pending' THEN a.account_id END) AS pending_accounts,
    COUNT(DISTINCT CASE WHEN c.email_verification_status = 'verified' THEN c.contact_id END) AS verified_contacts,
    COUNT(DISTINCT CASE WHEN c.email_verification_status = 'simulated_test' THEN c.contact_id END) AS simulated_test_contacts,
    COUNT(DISTINCT CASE WHEN e.event_type = 'sent' AND e.sequence_step = 1 THEN e.contact_id END) AS step_1_sent,
    COUNT(DISTINCT CASE WHEN e.event_type = 'sent' AND e.sequence_step = 2 THEN e.contact_id END) AS step_2_sent,
    COUNT(DISTINCT CASE WHEN e.event_type = 'skipped_stopped' AND e.sequence_step = 2 THEN e.contact_id END) AS step_2_skipped_stopped,
    COUNT(DISTINCT r.reply_id) AS total_replies,
    COUNT(DISTINCT CASE WHEN r.intent = 'Positive' THEN r.reply_id END) AS positive_replies,
    COUNT(DISTINCT CASE WHEN r.meeting_booked = 1 THEN r.reply_id END) AS meetings_booked,
    COUNT(DISTINCT CASE WHEN r.intent = 'Objection' THEN r.reply_id END) AS objections,
    COUNT(DISTINCT CASE WHEN r.intent = 'Unsubscribe' THEN r.reply_id END) AS unsubscribes,
    COUNT(DISTINCT CASE WHEN c.is_suppressed = 1 THEN c.contact_id END) AS suppressed_contacts
FROM accounts a
LEFT JOIN contacts c ON a.account_id = c.account_id
LEFT JOIN outreach_events e ON c.contact_id = e.contact_id
LEFT JOIN replies r ON c.contact_id = r.contact_id;

-- 2. Signal-Type Attribution Breakdown (Raw Counts)
SELECT
    a.signal_type,
    COUNT(DISTINCT a.account_id) AS total_accounts,
    COUNT(DISTINCT CASE WHEN a.review_status = 'approved' THEN a.account_id END) AS approved_accounts,
    COUNT(DISTINCT CASE WHEN e.event_type = 'sent' AND e.sequence_step = 1 THEN c.contact_id END) AS contacted_leads,
    COUNT(DISTINCT r.reply_id) AS total_replies,
    COUNT(DISTINCT CASE WHEN r.intent = 'Positive' THEN r.reply_id END) AS positive_replies,
    COUNT(DISTINCT CASE WHEN r.meeting_booked = 1 THEN r.reply_id END) AS meetings_booked,
    COUNT(DISTINCT CASE WHEN r.intent = 'Objection' THEN r.reply_id END) AS objections,
    COUNT(DISTINCT CASE WHEN r.intent = 'Unsubscribe' THEN r.reply_id END) AS unsubscribes,
    ROUND(AVG(a.priority_score), 1) AS avg_priority_score
FROM accounts a
LEFT JOIN contacts c ON a.account_id = c.account_id
LEFT JOIN outreach_events e ON c.contact_id = e.contact_id
LEFT JOIN replies r ON c.contact_id = r.contact_id
GROUP BY a.signal_type
ORDER BY meetings_booked DESC, positive_replies DESC, total_replies DESC, approved_accounts DESC;

-- 3. Account-Level Audit View
SELECT
    a.clay_row_id,
    a.company_domain,
    a.signal_type,
    a.priority_score,
    a.review_status,
    c.email_verification_status,
    c.is_suppressed,
    COALESCE(r.intent, '') AS reply_intent,
    COALESCE(r.meeting_booked, 0) AS meeting_booked
FROM accounts a
LEFT JOIN contacts c ON a.account_id = c.account_id
LEFT JOIN replies r ON c.contact_id = r.contact_id
ORDER BY a.priority_score DESC, a.clay_row_id ASC;
