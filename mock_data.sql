PRAGMA foreign_keys=ON;
BEGIN;
CREATE TABLE clients(id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE accounts(number TEXT PRIMARY KEY, client_id TEXT NOT NULL REFERENCES clients,
    title TEXT NOT NULL, currency TEXT NOT NULL, balance_minor INTEGER NOT NULL);
CREATE TABLE counterparties(id TEXT PRIMARY KEY, client_id TEXT NOT NULL REFERENCES clients,
    name TEXT NOT NULL, unp TEXT NOT NULL, recipient_account TEXT NOT NULL);
CREATE TABLE documents(
    id TEXT PRIMARY KEY, doc_type TEXT NOT NULL DEFAULT 'PAYDOCBY', status_id INTEGER NOT NULL,
    document_date TEXT NOT NULL, executed_at TEXT, payer_account TEXT NOT NULL REFERENCES accounts,
    counterparty_id TEXT REFERENCES counterparties, supplier TEXT, unp TEXT, recipient_account TEXT,
    amount_minor INTEGER CHECK(amount_minor > 0), currency TEXT, purpose TEXT,
    create_key TEXT UNIQUE, sign_key TEXT UNIQUE
);
CREATE TABLE write_calls(seq INTEGER PRIMARY KEY, request_id TEXT, method TEXT, route TEXT);
INSERT INTO clients VALUES ('demo','ИП Анна Левина'), ('studio','ИП Павел Рудый');
INSERT INTO accounts VALUES
 ('DEMO-BYN-1001','demo','Основной','BYN',1843650),
 ('DEMO-BYN-1002','demo','Резервный','BYN',500000),
 ('DEMO-BYN-2001','studio','Основной','BYN',675000);
INSERT INTO counterparties VALUES
 ('sever','demo','ООО «Север Снаб»','000000101','DEMO-BYN-4101'),
 ('sever-service','demo','ООО «Север Сервис»','000000102','DEMO-BYN-4102'),
 ('paper','demo','ООО «Бумажный склад»','000000103','DEMO-BYN-4103');
INSERT INTO documents(id,status_id,document_date,executed_at,payer_account,counterparty_id,
    supplier,unp,recipient_account,amount_minor,currency,purpose) VALUES
 ('DEMO-PAY-002',17041,'2026-11-18','2026-11-20T14:15:00','DEMO-BYN-1001','sever',
  'ООО «Север Снаб»','000000101','DEMO-BYN-4101',248050,'BYN','Оплата партии упаковки по счёту № 42'),
 ('DEMO-PAY-003',17020,'2026-11-25',NULL,'DEMO-BYN-1001','sever',
  'ООО «Север Снаб»','000000101','DEMO-BYN-4101',96000,'BYN','Аванс по счёту № 47'),
 ('DEMO-PAY-001',17041,'2026-11-19','2026-11-19T10:00:00','DEMO-BYN-1001','sever',
  'ООО «Север Снаб»','000000101','DEMO-BYN-4101',125000,'BYN','Оплата упаковки по счёту № 35'),
 ('DEMO-PAY-004',17041,'2026-11-23',NULL,'DEMO-BYN-1001','sever-service',
  'ООО «Север Сервис»','000000102','DEMO-BYN-4102',31500,'BYN','Обслуживание оборудования по счёту № 18');
COMMIT;
