-- Rodar DEPOIS do deploy do código que usa nuyu_lead_queue
-- (ver 20261130_rename_zapier_webhook_queue_to_nuyu_lead_queue.sql).
drop view if exists public.zapier_webhook_queue;
