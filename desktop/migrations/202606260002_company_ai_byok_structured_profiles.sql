-- Company-owned Gemini BYOK and structured candidate profiles.
-- Additive only. Do not apply from local tests; validate in staging as one reviewed migration.

create extension if not exists supabase_vault cascade;

alter table public.ai_provider_configs add column if not exists extraction_model text not null default 'gemini-2.5-flash';
alter table public.ai_provider_configs add column if not exists chat_model text not null default 'gemini-2.5-flash-lite';
alter table public.ai_provider_configs add column if not exists key_last4 text not null default '';
alter table public.ai_provider_configs add column if not exists last_tested_at timestamptz;
alter table public.ai_provider_configs add column if not exists last_test_status text not null default '';
alter table public.ai_provider_configs add column if not exists last_error_code text not null default '';

alter table public.ai_provider_configs drop constraint if exists ai_provider_configs_provider_check;
alter table public.ai_provider_configs add constraint ai_provider_configs_provider_check
check (provider in ('none','gemini','openai','anthropic','custom_openai'));

alter table public.candidates add column if not exists preferred_name text not null default '';
alter table public.candidates add column if not exists email text not null default '';
alter table public.candidates add column if not exists phone text not null default '';
alter table public.candidates add column if not exists linkedin_url text not null default '';
alter table public.candidates add column if not exists location text not null default '';
alter table public.candidates add column if not exists current_title text not null default '';
alter table public.candidates add column if not exists current_company text not null default '';
alter table public.candidates add column if not exists professional_summary text not null default '';
alter table public.candidates add column if not exists skills_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists roles_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists education_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists work_experience_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists certifications_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists projects_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists languages_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists resume_structured_json jsonb not null default '{}'::jsonb;
alter table public.candidates add column if not exists linkedin_structured_json jsonb not null default '{}'::jsonb;
alter table public.candidates add column if not exists source_documents_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists evidence_records_json jsonb not null default '[]'::jsonb;
alter table public.candidates add column if not exists confidence_by_section_json jsonb not null default '{}'::jsonb;
alter table public.candidates add column if not exists review_state text not null default 'pending';
alter table public.candidates add column if not exists review_reasons_json jsonb not null default '[]'::jsonb;

create or replace function public.smi_is_active_company_owner(company_uuid uuid)
returns boolean
language sql
stable
security definer
set search_path = public, auth
as $$
    select exists (
        select 1
        from public.companies c
        join public.company_memberships cm on cm.company_id = c.id
        where c.id = company_uuid
          and c.status = 'active'
          and cm.user_id = auth.uid()
          and cm.status = 'active'
          and cm.role = 'owner'
    );
$$;

create or replace function public.smi_valid_gemini_model(model_id text)
returns boolean
language sql
immutable
as $$
    select coalesce(model_id, '') in ('gemini-2.5-flash', 'gemini-2.5-flash-lite')
        or (
            coalesce(model_id, '') ~ '^gemini-[A-Za-z0-9][A-Za-z0-9.-]{1,62}$'
            and coalesce(model_id, '') !~ '(://|/|\?|&|=|\$|`|;|\\|\{|\})'
        );
$$;

create or replace function public.smi_company_ai_provider_status(company_uuid uuid)
returns table (
    provider text,
    configured boolean,
    extraction_model text,
    chat_model text,
    key_last4 text,
    last_tested_at timestamptz,
    last_test_status text,
    last_error_code text
)
language sql
stable
security definer
set search_path = public, auth
as $$
    select
        coalesce(c.provider, 'none') as provider,
        coalesce(c.configured, false) as configured,
        coalesce(c.extraction_model, 'gemini-2.5-flash') as extraction_model,
        coalesce(c.chat_model, 'gemini-2.5-flash-lite') as chat_model,
        coalesce(c.key_last4, '') as key_last4,
        c.last_tested_at,
        coalesce(c.last_test_status, '') as last_test_status,
        coalesce(c.last_error_code, '') as last_error_code
    from public.companies company
    left join public.ai_provider_configs c on c.company_id = company.id
    where company.id = company_uuid
      and company.status = 'active'
      and exists (
          select 1 from public.company_memberships cm
          where cm.company_id = company_uuid
            and cm.user_id = auth.uid()
            and cm.status = 'active'
      )
    limit 1;
$$;

create or replace function public.smi_save_company_gemini_provider(
    company_uuid uuid,
    gemini_api_key text,
    extraction_model text default 'gemini-2.5-flash',
    chat_model text default 'gemini-2.5-flash-lite'
)
returns jsonb
language plpgsql
volatile
security definer
set search_path = public, auth, vault
as $$
declare
    secret_name text;
    secret_id uuid;
begin
    if auth.uid() is null then
        raise exception 'authentication required';
    end if;
    if not public.smi_is_active_company_owner(company_uuid) then
        raise exception 'company owner required';
    end if;
    if not public.smi_valid_gemini_model(extraction_model) or not public.smi_valid_gemini_model(chat_model) then
        raise exception 'invalid gemini model';
    end if;
    if coalesce(trim(gemini_api_key), '') = '' then
        raise exception 'api key required';
    end if;

    secret_name := 'company-ai-gemini-' || company_uuid::text || '-' || replace(gen_random_uuid()::text, '-', '');
    select vault.create_secret(gemini_api_key, secret_name, 'SMI Finder company Gemini BYOK') into secret_id;

    update public.ai_provider_configs
    set provider = 'gemini',
        extraction_model = smi_save_company_gemini_provider.extraction_model,
        chat_model = smi_save_company_gemini_provider.chat_model,
        key_last4 = right(gemini_api_key, 4),
        encrypted_key_ref = secret_id::text,
        configured = true,
        last_tested_at = now(),
        last_test_status = 'success',
        last_error_code = '',
        base_url = null,
        model = smi_save_company_gemini_provider.extraction_model,
        updated_at = now()
    where company_id = company_uuid;

    if not found then
        insert into public.ai_provider_configs
            (company_id, provider, extraction_model, chat_model, key_last4, encrypted_key_ref, configured,
             last_tested_at, last_test_status, last_error_code, model)
        values
            (company_uuid, 'gemini', extraction_model, chat_model, right(gemini_api_key, 4), secret_id::text, true,
             now(), 'success', '', extraction_model);
    end if;

    insert into public.audit_events(company_id, actor_user_id, action, target_type, target_id, metadata)
    values (
        company_uuid,
        auth.uid(),
        'provider_configuration_change',
        'ai_provider',
        company_uuid::text,
        jsonb_build_object('provider', 'gemini', 'extraction_model', extraction_model, 'chat_model', chat_model)
    );

    insert into public.usage_events(company_id, user_id, event_type, metadata)
    values (company_uuid, auth.uid(), 'ai_connection_test', jsonb_build_object('provider', 'gemini', 'model', chat_model, 'success', true));

    return jsonb_build_object('ok', true);
end;
$$;

create or replace function public.smi_disconnect_company_ai_provider(company_uuid uuid)
returns jsonb
language plpgsql
volatile
security definer
set search_path = public, auth, vault
as $$
declare
    old_ref uuid;
begin
    if auth.uid() is null then
        raise exception 'authentication required';
    end if;
    if not public.smi_is_active_company_owner(company_uuid) then
        raise exception 'company owner required';
    end if;

    select nullif(encrypted_key_ref, '')::uuid into old_ref
    from public.ai_provider_configs
    where company_id = company_uuid;

    update public.ai_provider_configs
    set provider = 'none',
        configured = false,
        key_last4 = '',
        encrypted_key_ref = null,
        last_test_status = '',
        last_error_code = '',
        updated_at = now()
    where company_id = company_uuid;

    if old_ref is not null then
        perform vault.delete_secret(old_ref);
    end if;

    insert into public.audit_events(company_id, actor_user_id, action, target_type, target_id, metadata)
    values (company_uuid, auth.uid(), 'provider_disconnect', 'ai_provider', company_uuid::text, jsonb_build_object('provider', 'gemini'));

    return jsonb_build_object('ok', true);
end;
$$;

create or replace function public.smi_runtime_company_ai_secret(company_uuid uuid)
returns jsonb
language plpgsql
stable
security definer
set search_path = public, vault
as $$
declare
    config_row public.ai_provider_configs%rowtype;
    decrypted text;
begin
    select * into config_row
    from public.ai_provider_configs
    where company_id = company_uuid
      and provider = 'gemini'
      and configured = true;

    if config_row.company_id is null then
        return jsonb_build_object('configured', false);
    end if;

    select decrypted_secret into decrypted
    from vault.decrypted_secrets
    where id = config_row.encrypted_key_ref::uuid
    limit 1;

    return jsonb_build_object(
        'configured', decrypted is not null,
        'provider', 'gemini',
        'api_key', decrypted,
        'extraction_model', config_row.extraction_model,
        'chat_model', config_row.chat_model
    );
end;
$$;

revoke all on function public.smi_runtime_company_ai_secret(uuid) from anon, authenticated;
grant execute on function public.smi_runtime_company_ai_secret(uuid) to service_role;

grant execute on function public.smi_company_ai_provider_status(uuid) to authenticated;
grant execute on function public.smi_save_company_gemini_provider(uuid, text, text, text) to authenticated;
grant execute on function public.smi_disconnect_company_ai_provider(uuid) to authenticated;

drop policy if exists provider_configs_owner_write on public.ai_provider_configs;
create policy provider_configs_no_direct_client_access on public.ai_provider_configs
for all using (false)
with check (false);
