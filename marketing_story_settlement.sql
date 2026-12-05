-- Stories-only accounting. Amounts ending in _nusd are billionths of one US dollar.
CREATE OR REPLACE FUNCTION public.marketing_reserve_story(p_owner bigint, p_project uuid, p_operation uuid)
RETURNS text LANGUAGE plpgsql SECURITY INVOKER SET search_path = public, pg_temp AS $$
DECLARE
    budget public.marketing_budgets;
    billing_day date := (now() AT TIME ZONE 'Europe/Berlin')::date;
    month_start date := date_trunc('month', billing_day::timestamp)::date;
    day_total numeric;
    month_total numeric;
BEGIN
    IF p_operation IS NULL THEN RAISE EXCEPTION 'Missing Story operation'; END IF;
    SELECT * INTO budget FROM public.marketing_budgets
      WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' FOR UPDATE;
    IF NOT FOUND THEN RETURN 'no_budget'; END IF;
    IF EXISTS (SELECT 1 FROM public.marketing_spend
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' AND operation_id=p_operation)
    THEN RETURN 'already_reserved'; END IF;

    SELECT coalesce(sum(cost.cents) FILTER (WHERE s.budget_day=billing_day),0),coalesce(sum(cost.cents),0)
      INTO day_total,month_total
      FROM public.marketing_spend s
      LEFT JOIN public.agency_stagirite_tasks t
        ON t.id=md5('story-finance:'||s.operation_id::text)::uuid
        AND t.owner_telegram_id=s.owner_id AND t.task_kind='neona_story_finance'
      CROSS JOIN LATERAL (
          SELECT CASE WHEN t.result->>'state'='completed' THEN (t.result->>'actual_nusd')::numeric / 10000000
               ELSE greatest(coalesce(s.actual_cents,s.estimate_cents),
                             coalesce((t.result->>'actual_nusd')::numeric / 10000000,0)) END AS cents
      ) cost
     WHERE s.owner_id=p_owner AND s.project_id=p_project AND s.agent_id='neona'
       AND s.budget_day >= month_start AND s.budget_day < month_start + interval '1 month';
    IF day_total+2 > budget.daily_cents OR month_total+2 > budget.monthly_cents THEN RETURN 'limit_reached'; END IF;
    INSERT INTO public.marketing_spend(owner_id,project_id,agent_id,operation_id,budget_day,estimate_cents)
      VALUES(p_owner,p_project,'neona',p_operation,billing_day,2);
    INSERT INTO public.agency_stagirite_tasks(id,owner_telegram_id,task_kind,assignment,status,result)
      VALUES(md5('story-finance:'||p_operation::text)::uuid,p_owner,'neona_story_finance',
             'Резерв Stories','В работе',jsonb_build_object('state','active'));
    RETURN 'reserved';
END;
$$;

CREATE OR REPLACE FUNCTION public.marketing_settle_story(
    p_owner bigint, p_project uuid, p_operation uuid, p_actual_nusd bigint,
    p_unknown boolean, p_requests jsonb
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = public, pg_temp AS $$
DECLARE settlement jsonb;
BEGIN
    IF p_actual_nusd IS NULL OR p_actual_nusd < 0 OR p_unknown IS NULL
       OR jsonb_typeof(p_requests) IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'Invalid Story settlement'; END IF;
    PERFORM 1 FROM public.marketing_budgets
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' FOR UPDATE;
    IF NOT FOUND OR NOT EXISTS (SELECT 1 FROM public.marketing_spend
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' AND operation_id=p_operation)
    THEN RETURN false; END IF;
    settlement := jsonb_build_object(
        'state', CASE WHEN p_unknown THEN 'unknown' ELSE 'completed' END,
        'actual_nusd', p_actual_nusd, 'requests', p_requests
    );
    UPDATE public.agency_stagirite_tasks SET result=settlement, status='Выполнено'
     WHERE id=md5('story-finance:'||p_operation::text)::uuid
       AND owner_telegram_id=p_owner AND task_kind='neona_story_finance'
       AND (result->>'state'='active' OR result=settlement);
    IF NOT FOUND THEN RETURN false; END IF;
    IF NOT p_unknown THEN
        IF NOT public.marketing_record_spend(p_owner,p_project,'neona',p_operation,
            ceil(p_actual_nusd::numeric / 10000000)::bigint)
        THEN RAISE EXCEPTION 'Shared ledger settlement was not confirmed'; END IF;
    END IF;
    RETURN true;
END;
$$;

CREATE OR REPLACE VIEW public.marketing_story_accounting WITH (security_invoker=true) AS
SELECT s.owner_id, s.project_id, s.operation_id, s.budget_day,
    CASE
        WHEN f.result->>'state'='completed' OR s.actual_cents IS NOT NULL THEN 'completed'
        WHEN f.result->>'state'='active' AND f.created_at >= now()-interval '10 minutes' THEN 'active'
        ELSE 'unknown'
    END AS state,
    coalesce((f.result->>'actual_nusd')::bigint,s.actual_cents*10000000,0) AS actual_nusd,
    CASE WHEN f.result->>'state'='completed' OR s.actual_cents IS NOT NULL THEN 0
         ELSE greatest(s.estimate_cents*10000000-coalesce((f.result->>'actual_nusd')::bigint,0),0)
    END AS held_nusd,
    CASE WHEN f.result->>'state'='completed' THEN
         greatest(s.estimate_cents*10000000-(f.result->>'actual_nusd')::bigint,0)
         ELSE 0 END AS released_nusd,
    coalesce(d.status='Выполнено',false) AS draft_processing_completed,
    d.result->>'outcome' AS draft_outcome
FROM public.marketing_spend s
LEFT JOIN public.agency_stagirite_tasks f
    ON f.id=md5('story-finance:'||s.operation_id::text)::uuid
    AND f.owner_telegram_id=s.owner_id AND f.task_kind='neona_story_finance'
LEFT JOIN public.agency_stagirite_tasks d
    ON d.id=s.operation_id AND d.owner_telegram_id=s.owner_id AND d.task_kind='neona_story_prepared_reply'
WHERE s.agent_id='neona' AND (f.id IS NOT NULL OR d.id IS NOT NULL);

REVOKE ALL ON FUNCTION public.marketing_reserve_story(bigint,uuid,uuid),
    public.marketing_settle_story(bigint,uuid,uuid,bigint,boolean,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.marketing_reserve_story(bigint,uuid,uuid),
    public.marketing_settle_story(bigint,uuid,uuid,bigint,boolean,jsonb) TO service_role;
REVOKE ALL ON public.marketing_story_accounting FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.marketing_story_accounting TO service_role;
