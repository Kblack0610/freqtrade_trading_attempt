-- tr-627: the fills view reads paper_orders only WHERE contracts > 0 (the filled ones, about a tenth), so a range read
-- of its open_date or close_date uses these partial indexes instead of scanning every order. paper_orders_settled_at
-- (076) had no other reader, so the partial one replaces it; paper_orders_sent_at stays for the order counts in
-- web/history.py, which count unfilled orders too. Revert is the DROPs and 076's CREATE.
DROP INDEX paper_orders_settled_at;
CREATE INDEX paper_orders_fill_open ON paper_orders (sent_at) WHERE contracts > 0;
CREATE INDEX paper_orders_fill_close ON paper_orders (settled_at) WHERE contracts > 0;
