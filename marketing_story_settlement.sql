-- Amounts in story_finance are integer billionths of one US dollar.
ALTER TABLE public.marketing_spend ADD COLUMN IF NOT EXISTS story_finance jsonb;
ALTER TABLE public.marketing_spend ADD COLUMN IF NOT EXISTS story_reserved_at timestamptz;

CREATE OR REPLACE FUNCTION public.marketing_reserve_spend(
    p_owner bigint, p_project uuid, p_agent text, p_operation uuid, p_estimate bigint
) RETURNS text
LANGUAGE plpgsql SECURITY INVOKER SET search_path = public, pg_temp AS $$
DECLARE
    budget public.marketing_budgets;
    billing_day date := (now() AT TIME ZONE 'Europe/Berlin')::date;
    month_start date := date_trunc('month', billing_day::timestamp)::date;
    day_total numeric;
    month_total numeric;
    previous_estimate bigint;
BEGIN
    IF p_estimate IS NULL OR p_estimate <= 0 OR p_operation IS NULL THEN
        RAISE EXCEPTION 'Invalid spending reservation';
    END IF;
    SELECT * INTO budget FROM public.marketing_budgets
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id=p_agent FOR UPDATE;
    IF NOT FOUND THEN RETURN 'no_budget'; END IF;
    SELECT estimate_cents INTO previous_estimate FROM public.marketing_spend
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id=p_agent
          AND operation_id=p_operation;
    IF FOUND THEN
        IF previous_estimate <> p_estimate THEN RAISE EXCEPTION 'Reservation mismatch'; END IF;
        RETURN 'already_reserved';
    END IF;
    SELECT coalesce(sum(CASE WHEN story_finance->>'state'='completed' THEN (story_finance->>'actual_nusd')::numeric / 10000000 ELSE greatest(coalesce(actual_cents,estimate_cents), coalesce((story_finance->>'actual_nusd')::numeric / 10000000,0)) END) FILTER (WHERE budget_day=billing_day),0),
           coalesce(sum(CASE WHEN story_finance->>'state'='completed' THEN (story_finance->>'actual_nusd')::numeric / 10000000 ELSE greatest(coalesce(actual_cents,estimate_cents), coalesce((story_finance->>'actual_nusd')::numeric / 10000000,0)) END),0)
      INTO day_total,month_total FROM public.marketing_spend
     WHERE owner_id=p_owner AND project_id=p_project AND agent_id=p_agent
       AND budget_day >= month_start AND budget_day < month_start + interval '1 month';
    IF day_total+p_estimate > budget.daily_cents OR month_total+p_estimate > budget.monthly_cents THEN
        RETURN 'limit_reached';
    END IF;
    INSERT INTO public.marketing_spend(owner_id, project_id, agent_id, operation_id, budget_day, estimate_cents)
    VALUES(p_owner,p_project,p_agent,p_operation,billing_day,p_estimate);
    RETURN 'reserved';
END;
$$;


CREATE OR REPLACE FUNCTION public.marketing_reserve_story(p_owner bigint, p_project uuid, p_operation uuid)
RETURNS text LANGUAGE plpgsql SECURITY INVOKER SET search_path = public, pg_temp AS $$
DECLARE decision text;
BEGIN
    decision := public.marketing_reserve_spend(p_owner,p_project,'neona',p_operation,2);
    IF decision='reserved' THEN
        UPDATE public.marketing_spend SET story_reserved_at=clock_timestamp(),
            story_finance=jsonb_build_object('state','active')
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' AND operation_id=p_operation;
    END IF;
    RETURN decision;
END;
$$;

CREATE OR REPLACE FUNCTION public.marketing_settle_story(
    p_owner bigint, p_project uuid, p_operation uuid, p_actual_nusd bigint,
    p_unknown boolean, p_requests jsonb
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = public, pg_temp AS $$
DECLARE settlement jsonb;
BEGIN
    IF p_actual_nusd IS NULL OR p_actual_nusd < 0 OR p_unknown IS NULL
       OR jsonb_typeof(p_requests) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Invalid Story settlement';
    END IF;
    PERFORM 1 FROM public.marketing_budgets
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' FOR UPDATE;
    settlement := jsonb_build_object(
        'state', CASE WHEN p_unknown THEN 'unknown' ELSE 'completed' END,
        'actual_nusd', p_actual_nusd, 'requests', p_requests
    );
    UPDATE public.marketing_spend SET story_finance=settlement,
        actual_cents=CASE WHEN p_unknown THEN NULL ELSE ceil(p_actual_nusd::numeric / 10000000)::bigint END
    WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' AND operation_id=p_operation
      AND (story_finance->>'state'='active' OR story_finance=settlement);
    RETURN FOUND;
END;
$$;

CREATE OR REPLACE VIEW public.marketing_story_accounting WITH (security_invoker=true) AS
SELECT s.owner_id, s.project_id, s.operation_id, s.budget_day,
    CASE
        WHEN story_finance->>'state'='completed' OR actual_cents IS NOT NULL THEN 'completed'
        WHEN story_finance->>'state'='active' AND story_reserved_at >= now()-interval '10 minutes' THEN 'active'
        ELSE 'unknown'
    END AS state,
    coalesce((story_finance->>'actual_nusd')::bigint, actual_cents*10000000, 0) AS actual_nusd,
    CASE WHEN story_finance->>'state'='completed' OR actual_cents IS NOT NULL THEN 0
         ELSE greatest(estimate_cents*10000000-coalesce((story_finance->>'actual_nusd')::bigint,0),0)
    END AS held_nusd,
    CASE WHEN story_finance->>'state'='completed' THEN
         greatest(estimate_cents*10000000-(story_finance->>'actual_nusd')::bigint,0)
         ELSE 0 END AS released_nusd,
    coalesce(t.status='Выполнено', false) AS draft_processing_completed,
    t.result->>'outcome' AS draft_outcome
FROM public.marketing_spend s
LEFT JOIN public.agency_stagirite_tasks t
    ON t.id=s.operation_id AND t.owner_telegram_id=s.owner_id AND t.task_kind='neona_story_prepared_reply'
WHERE s.agent_id='neona' AND (s.story_finance IS NOT NULL OR t.id IS NOT NULL);

REVOKE ALL ON FUNCTION public.marketing_reserve_story(bigint,uuid,uuid),
    public.marketing_settle_story(bigint,uuid,uuid,bigint,boolean,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.marketing_reserve_story(bigint,uuid,uuid),
    public.marketing_settle_story(bigint,uuid,uuid,bigint,boolean,jsonb) TO service_role;
REVOKE ALL ON public.marketing_story_accounting FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.marketing_story_accounting TO service_role;
