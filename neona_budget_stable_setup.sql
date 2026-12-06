-- Deploy before enabling the Director's STABLE Telegram route.
BEGIN;

CREATE OR REPLACE FUNCTION public.marketing_reserve_neona(
    p_owner bigint, p_project uuid, p_operation uuid, p_kind text, p_estimate bigint
) RETURNS text
LANGUAGE plpgsql SECURITY INVOKER SET search_path = public, pg_temp AS $$
DECLARE
    budget public.marketing_budgets;
    billing_day date := (now() AT TIME ZONE 'Europe/Berlin')::date;
    month_start date := date_trunc('month', billing_day::timestamp)::date;
    total numeric;
    story_day numeric;
    story_month numeric;
    audio_month numeric;
BEGIN
    IF p_kind IS NULL OR p_kind NOT IN ('stories','dialogue','transcription')
       OR p_operation IS NULL OR p_estimate IS NULL OR p_estimate NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'Invalid Neona reservation';
    END IF;
    SELECT * INTO budget FROM public.marketing_budgets
      WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' FOR UPDATE;
    IF NOT FOUND THEN RETURN 'no_budget'; END IF;
    IF EXISTS (SELECT 1 FROM public.marketing_spend
        WHERE owner_id=p_owner AND project_id=p_project AND agent_id='neona' AND operation_id=p_operation)
    THEN RETURN 'already_reserved'; END IF;

    WITH entries AS (
        SELECT s.budget_day,
               CASE t.assignment WHEN 'dialogue' THEN 'dialogue'
                   WHEN 'transcription' THEN 'transcription'
                   ELSE CASE WHEN t.id IS NOT NULL THEN 'stories' ELSE 'legacy' END END AS kind,
               CASE WHEN t.result->>'state'='completed' THEN (t.result->>'actual_nusd')::numeric/10000000
                    ELSE greatest(coalesce(s.actual_cents,s.estimate_cents),
                                  coalesce((t.result->>'actual_nusd')::numeric/10000000,0)) END AS cents,
               CASE WHEN t.result->>'state'='completed' THEN coalesce((
                    SELECT sum((req->>'actual_nusd')::numeric)/10000000
                      FROM jsonb_array_elements(coalesce(t.result->'requests','[]'::jsonb)) req
                     WHERE req->>'kind'='audio'
                    ),0) ELSE s.estimate_cents END AS potential_audio
          FROM public.marketing_spend s
          LEFT JOIN public.agency_stagirite_tasks t
            ON t.id=md5('story-finance:'||s.operation_id::text)::uuid
           AND t.owner_telegram_id=s.owner_id AND t.task_kind='neona_story_finance'
         WHERE s.owner_id=p_owner AND s.project_id=p_project AND s.agent_id='neona'
           AND s.budget_day >= month_start AND s.budget_day < month_start + interval '1 month'
    )
    SELECT coalesce(sum(cents),0),
           coalesce(sum(cents) FILTER (WHERE kind='stories' AND budget_day=billing_day),0),
           coalesce(sum(cents) FILTER (WHERE kind='stories'),0),
           coalesce(sum(CASE kind WHEN 'transcription' THEN cents
                                  WHEN 'stories' THEN potential_audio ELSE 0 END),0)
      INTO total,story_day,story_month,audio_month FROM entries;

    IF total+p_estimate > budget.monthly_cents
       OR (p_kind='stories' AND (story_day+p_estimate > budget.daily_cents OR story_month+p_estimate > 100))
       OR (p_kind IN ('transcription','stories') AND audio_month+p_estimate > 100)
    THEN RETURN 'limit_reached'; END IF;

    INSERT INTO public.marketing_spend(owner_id,project_id,agent_id,operation_id,budget_day,estimate_cents)
      VALUES(p_owner,p_project,'neona',p_operation,billing_day,p_estimate);
    INSERT INTO public.agency_stagirite_tasks(id,owner_telegram_id,task_kind,assignment,status,result)
      VALUES(md5('story-finance:'||p_operation::text)::uuid,p_owner,'neona_story_finance',
             p_kind,'В работе',jsonb_build_object('state','active'));
    RETURN 'reserved';
END;
$$;

REVOKE ALL ON FUNCTION public.marketing_reserve_neona(bigint,uuid,uuid,text,bigint)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.marketing_reserve_neona(bigint,uuid,uuid,text,bigint) TO service_role;

CREATE OR REPLACE FUNCTION public.marketing_reserve_story(p_owner bigint, p_project uuid, p_operation uuid)
 RETURNS text
 LANGUAGE plpgsql
 SET search_path TO 'public', 'pg_temp'
AS $function$
DECLARE
    budget public.marketing_budgets;
    billing_day date := (now() AT TIME ZONE 'Europe/Berlin')::date;
    month_start date := date_trunc('month', billing_day::timestamp)::date;
    day_total numeric;
    month_total numeric;
BEGIN
    IF p_owner=235805138 THEN
        RETURN public.marketing_reserve_neona(p_owner,p_project,p_operation,'stories',2);
    END IF;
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
$function$
;

DO $$
BEGIN
    UPDATE public.marketing_budgets SET monthly_cents=300
      WHERE owner_id=235805138 AND project_id='a7155944-3308-5ead-a160-152c6c74ff62'
        AND agent_id='neona' AND daily_cents=10 AND monthly_cents IN (100,300);
    IF NOT FOUND THEN RAISE EXCEPTION 'Expected Director Neona budget not found'; END IF;
END;
$$;

COMMIT;
