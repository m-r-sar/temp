# Діаграми для звіту (Mermaid)

Відкрийте цей файл у GitHub/GitLab (рендерить Mermaid) або вставте код на https://mermaid.live,
експортуйте у PNG/SVG і додайте до звіту.

## 1. Архітектура

```mermaid
flowchart LR
  U[Покупці / curl / lab6.py] -->|HTTP 8080| SHOP
  subgraph VPC us-east-1
    subgraph SGshop[SG lab6-shop: 8080 з інтернету, 22 з моєї IP]
      SHOP[EC2 Магазин<br/>координатор 2PC]
    end
    subgraph SGwh[SG lab6-warehouse: 8081 лише від SG shop]
      WH[EC2 Склад<br/>учасник]
    end
    subgraph SGbank[SG lab6-bank: 8082 лише від SG shop]
      BANK[EC2 Банк<br/>учасник]
    end
    subgraph SGrds[SG lab6-rds: 3306 лише від SG сервісів]
      RDS[(RDS MySQL<br/>БД shop / warehouse / bank)]
    end
  end
  S3[(S3 бакет<br/>receipts/ , backups/)]
  SHOP -->|prepare / commit / abort| WH
  SHOP -->|prepare / commit / abort| BANK
  SHOP --> RDS
  WH --> RDS
  BANK --> RDS
  SHOP -->|чеки JSON| S3
```

## 2. Рівень 1: POST /orders (успіх)

```mermaid
sequenceDiagram
  participant C as Покупець
  participant S as Магазин
  participant W as Склад
  participant B as Банк
  C->>S: POST /orders
  S->>S: INSERT order PENDING
  S->>W: POST /reserve
  W->>W: UPDATE stock SET qty=qty-1 WHERE qty>=1 (атомарно)
  W-->>S: ok
  S->>B: POST /charge
  B->>B: UPDATE accounts SET balance=balance-1000 WHERE balance>=1000
  B-->>S: ok
  S->>S: order CONFIRMED + чек у S3
  S-->>C: 201 CONFIRMED
```

## 3. Рівень 1: невдалий випадок (у Банку немає грошей)

```mermaid
sequenceDiagram
  participant C as Покупець
  participant S as Магазин
  participant W as Склад
  participant B as Банк
  C->>S: POST /orders
  S->>W: POST /reserve
  W-->>S: ok (товар утримано)
  S->>B: POST /charge
  B-->>S: ok=false, insufficient_funds
  S->>W: POST /release (компенсація)
  W-->>S: RELEASED (товар повернуто)
  S-->>C: 402 insufficient_funds
```

## 4. Рівень 2 (2PC): успіх

```mermaid
sequenceDiagram
  participant C as Покупець
  participant S as Магазин (координатор)
  participant L as tx_log (БД shop)
  participant W as Склад
  participant B as Банк
  C->>S: POST /orders
  S->>L: tx_id STARTED (+ order PENDING)
  par Фаза 1
    S->>W: POST /tx/id/prepare
    W->>W: INSERT tx PREPARED + UPDATE stock (одна транзакція БД)
    W-->>S: YES
  and
    S->>B: POST /tx/id/prepare
    B->>B: INSERT tx PREPARED + UPDATE balance (одна транзакція БД)
    B-->>S: YES
  end
  Note over S: DECISION_DELAY (вікно для імітації збою)
  S->>L: COMMIT + order CONFIRMED (одна транзакція) — точка невідворотності
  par Фаза 2
    S->>W: POST /tx/id/commit
    W-->>S: COMMITTED
  and
    S->>B: POST /tx/id/commit
    B-->>S: COMMITTED
  end
  S->>S: чек у S3
  S-->>C: 201 CONFIRMED
```

## 5. Рівень 2 (2PC): невдалий випадок (голос NO)

```mermaid
sequenceDiagram
  participant C as Покупець
  participant S as Магазин (координатор)
  participant L as tx_log
  participant W as Склад
  participant B as Банк
  C->>S: POST /orders (u1, баланс 500)
  S->>L: STARTED
  par Фаза 1
    S->>W: prepare
    W-->>S: YES (товар утримано, PREPARED)
  and
    S->>B: prepare
    B-->>S: NO (insufficient_funds)
  end
  S->>L: ABORT + order FAILED
  par Фаза 2
    S->>W: abort
    W->>W: qty+1, ABORTED
    W-->>S: ABORTED
  and
    S->>B: abort
    B-->>S: ABORTED
  end
  S-->>C: 402 insufficient_funds
```

## 6. Відновлення координатора після збою (сценарій 2.3)

```mermaid
sequenceDiagram
  participant S as Магазин
  participant L as tx_log
  participant W as Склад
  participant B as Банк
  Note over S,B: обидва учасники PREPARED, DECISION_DELAY іде
  S--xS: SIGKILL
  Note over S: systemd Restart=always
  S->>L: recover(): знайдено STARTED без рішення
  S->>L: ABORT + order FAILED
  S->>W: abort (finisher)
  W-->>S: ABORTED (товар повернуто)
  S->>B: abort (finisher)
  B-->>S: ABORTED (гроші повернуто)
```
