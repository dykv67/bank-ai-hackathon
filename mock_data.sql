CREATE TABLE counterparties (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    unp TEXT NOT NULL UNIQUE
);

CREATE TABLE documents (
    id TEXT PRIMARY KEY,
    counterparty_id TEXT NOT NULL REFERENCES counterparties(id),
    doc_type TEXT NOT NULL,
    status_id INTEGER NOT NULL,
    document_date TEXT NOT NULL,
    executed_at TEXT,
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL,
    purpose TEXT NOT NULL
);

PRAGMA foreign_keys = ON;

INSERT INTO counterparties (id, name, unp) VALUES
    ('sever', 'ООО «Север Снаб»', '000000101'),
    ('sever-service', 'ООО «Север Сервис»', '000000102'),
    ('paper', 'ООО «Бумажный склад»', '000000103');

INSERT INTO documents VALUES
    ('DEMO-PAY-002', 'sever', 'PAYDOCBY', 17041, '2026-11-18', '2026-11-20T14:15:00',
     248050, 'BYN', 'Оплата партии упаковки по счёту № 42'),
    ('DEMO-PAY-003', 'sever', 'PAYDOCBY', 17020, '2026-11-25', NULL,
     96000, 'BYN', 'Аванс по счёту № 47'),
    ('DEMO-PAY-001', 'sever', 'PAYDOCBY', 17041, '2026-11-19', '2026-11-19T10:00:00',
     125000, 'BYN', 'Оплата упаковки по счёту № 35'),
    ('DEMO-PAY-004', 'sever-service', 'PAYDOCBY', 17041, '2026-11-23', NULL,
     31500, 'BYN', 'Обслуживание оборудования по счёту № 18');
