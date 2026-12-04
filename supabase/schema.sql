-- ============================================================
-- Attendance system - Supabase schema
-- Usage: Supabase Dashboard -> SQL Editor -> New query -> paste this file -> Run
-- ============================================================

-- employees table
create table if not exists employees (
  id         bigint generated always as identity primary key,
  staff_id   text,
  name       text not null,
  pin        text,
  labor_type text,          -- IDL / DL
  active     boolean not null default true,
  created_at timestamptz not null default now()
);
create unique index if not exists uq_employees_staff_id on employees(staff_id);
create unique index if not exists uq_employees_name on employees(name);

-- email contact, Shift Lead priority order, and Shift Coverage visibility
alter table employees add column if not exists email text;
alter table employees add column if not exists lead_priority int not null default 999;
alter table employees add column if not exists show_in_coverage boolean not null default true;

update employees set lead_priority = 1
where replace(lower(name), ' ', '') like '%yiyang%' and lead_priority = 999;
update employees set lead_priority = 2
where replace(lower(name), ' ', '') like '%linyun%' and lead_priority = 999;
update employees set lead_priority = 1
where replace(lower(name), ' ', '') like '%hazim%' and upper(coalesce(labor_type, '')) <> 'IDL' and lead_priority = 999;
update employees set lead_priority = 2
where replace(lower(name), ' ', '') like '%faiz%' and upper(coalesce(labor_type, '')) <> 'IDL' and lead_priority = 999;
update employees set lead_priority = 3
where replace(lower(name), ' ', '') like '%adam%' and upper(coalesce(labor_type, '')) <> 'IDL' and lead_priority = 999;

update employees set show_in_coverage = false
where (
  replace(lower(name), ' ', '') like '%hanies%'
  or replace(lower(name), ' ', '') like '%aireen%'
  or replace(lower(name), ' ', '') like '%aifreen%'
) and show_in_coverage = true;

-- attendance records table
create table if not exists records (
  id          bigint generated always as identity primary key,
  employee_id bigint not null references employees(id) on delete cascade,
  action      text not null check (action in ('in','out')),
  ts          timestamptz not null default now(),
  ip          text,
  note        text not null default ''
);
create index if not exists idx_records_emp on records(employee_id, id desc);
create index if not exists idx_records_emp_ts on records(employee_id, ts desc, id desc);
create index if not exists idx_records_ts on records(ts desc);

-- clock-in/out GPS coordinates (nullable: older records have no location)
alter table records add column if not exists lat double precision;
alter table records add column if not exists lng double precision;

-- settings table (admin PIN, shift coverage, escalation contact, location geofence etc.)
create table if not exists settings (
  key   text primary key,
  value text not null
);

insert into settings(key, value) values
  ('shift_day_period', '08:00 – 20:00'),
  ('shift_night_enabled', 'true'),
  ('shift_night_period', '20:00 – 08:00'),
  ('shift_target_headcount', '0'),
  ('shift_gap_details', 'N/A'),
  ('escalation_name', 'Eric Chien'),
  ('escalation_designation', 'Manager'),
  ('escalation_contact', 'Eric_Chien@wiwynn.com'),
  ('escalation_backup', 'N/A'),
  ('company_lat', '1.6183056'),
  ('company_lng', '103.52175'),
  ('company_label', 'Company'),
  ('company_radius_km', '5'),
  ('location_required', 'true')
on conflict (key) do nothing;

alter table employees enable row level security;
alter table records enable row level security;
alter table settings enable row level security;

-- employee directory: table access is restricted by RLS (no direct public SELECT).
-- Read access is strictly mediated through RPC functions (lookup_employee, active_now, admin_list_employees).
drop policy if exists "employees list readable" on employees;

-- 14-hour auto-close mechanism for expired shifts:
-- Clocks out any active employee whose latest record is 'in' from >14 hours ago.
-- Timestamp is set to (in_ts + interval '14 hours') [Option A].
create or replace function auto_clock_out_expired()
returns int
language plpgsql
security definer
set search_path = public
as $$
declare
  v_count int := 0;
  r record;
begin
  for r in
    select e.id as emp_id, lr.id as last_record_id, lr.ts as in_ts
    from employees e
    join lateral (
      select id, action, ts
      from records
      where employee_id = e.id
      order by ts desc, id desc
      limit 1
    ) lr on true
    where e.active
      and lr.action = 'in'
      and (now() - lr.ts) > interval '14 hours'
  loop
    insert into records(employee_id, action, ts, note)
    values (r.emp_id, 'out', r.in_ts + interval '14 hours', 'auto clock-out (14h limit)');
    v_count := v_count + 1;
  end loop;

  return v_count;
end;
$$;

-- clock in/out by employee id (no PIN; only checks the employee exists and is active)
-- enforces GPS geofence on Clock In when settings.location_required <> 'false'; Clock Out is unrestricted
drop function if exists clock(bigint, text, text);
drop function if exists clock(bigint, text);
create or replace function clock(
  p_emp_id bigint, p_action text,
  p_lat double precision default null, p_lng double precision default null
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_last         text;
  v_last_ts      timestamptz;
  v_ts           timestamptz;
  v_label        text;
  v_past         text;
  v_loc_req_txt  text;
  v_loc_required boolean := true;
  v_comp_lat     double precision;
  v_comp_lng     double precision;
  v_radius_txt   text;
  v_radius_km    double precision := 5;
  v_dist_km      double precision := null;
begin
  if p_action not in ('in', 'out') then
    return jsonb_build_object('ok', false, 'msg', 'Invalid action');
  end if;

  if not exists (
    select 1 from employees where id = p_emp_id and active
  ) then
    return jsonb_build_object('ok', false, 'msg', 'Employee not found or inactive');
  end if;

  -- Settle any expired shifts (>14h) across the board first
  perform auto_clock_out_expired();

  select r.action, r.ts into v_last, v_last_ts
  from records r
  where r.employee_id = p_emp_id
  order by r.ts desc, r.id desc limit 1;

  v_label := case when p_action = 'in' then 'Clocked in' else 'Clocked out' end;
  v_past := case when p_action = 'in' then 'clocked in' else 'clocked out' end;

  if p_action = 'out' and v_last is null then
    return jsonb_build_object('ok', false, 'msg', 'You have not clocked in yet. Please clock in first.');
  end if;

  if v_last = p_action then
    return jsonb_build_object('ok', false, 'msg', 'You have already ' || v_past);
  end if;

  -- 15-second anti-double-click protection:
  -- Prevent employee from immediately clocking out within 15 seconds of clocking in
  if p_action = 'out' and v_last = 'in' and (now() - v_last_ts) < interval '15 seconds' then
    return jsonb_build_object(
      'ok', false,
      'msg', '⚠️ You just clocked in less than 15 seconds ago. Please wait a moment before clocking out.'
    );
  end if;

  -- Server-side geofence verification (Clock In ONLY; Clock Out is never restricted)
  select value into v_loc_req_txt from settings where key = 'location_required';
  v_loc_required := coalesce(lower(nullif(btrim(v_loc_req_txt), '')), 'true') <> 'false';

  select nullif(btrim(value), '')::double precision into v_comp_lat from settings where key = 'company_lat';
  select nullif(btrim(value), '')::double precision into v_comp_lng from settings where key = 'company_lng';
  select value into v_radius_txt from settings where key = 'company_radius_km';
  begin
    if v_radius_txt is not null and btrim(v_radius_txt) <> '' and v_radius_txt::double precision > 0 then
      v_radius_km := v_radius_txt::double precision;
    end if;
  exception when others then
    v_radius_km := 5;
  end;

  if p_action = 'in' then
    if v_loc_required then
      if v_comp_lat is null or v_comp_lng is null then
        return jsonb_build_object(
          'ok', false,
          'msg', 'Company location is not configured. Please contact an administrator.'
        );
      end if;

      if p_lat is null or p_lng is null
         or p_lat < -90 or p_lat > 90 or p_lng < -180 or p_lng > 180 then
        return jsonb_build_object(
          'ok', false,
          'msg', 'Location is required to clock in. Please enable GPS/Location access and try again.'
        );
      end if;

      v_dist_km := round((6371 * acos(least(1, greatest(-1,
        sin(radians(v_comp_lat)) * sin(radians(p_lat)) +
        cos(radians(v_comp_lat)) * cos(radians(p_lat)) * cos(radians(p_lng - v_comp_lng))
      ))))::numeric, 2)::double precision;

      if v_dist_km > v_radius_km then
        return jsonb_build_object(
          'ok', false,
          'msg', format('Outside allowed area (%s km from site; must be within %s km to clock in).', v_dist_km, v_radius_km),
          'distance_km', v_dist_km,
          'radius_km', v_radius_km
        );
      end if;
    elsif v_comp_lat is not null and v_comp_lng is not null
          and p_lat is not null and p_lng is not null
          and p_lat >= -90 and p_lat <= 90 and p_lng >= -180 and p_lng <= 180 then
      v_dist_km := round((6371 * acos(least(1, greatest(-1,
        sin(radians(v_comp_lat)) * sin(radians(p_lat)) +
        cos(radians(v_comp_lat)) * cos(radians(p_lat)) * cos(radians(p_lng - v_comp_lng))
      ))))::numeric, 2)::double precision;
    end if;
  end if;

  v_ts := now();
  insert into records(employee_id, action, ts, lat, lng)
  values (p_emp_id, p_action, v_ts, p_lat, p_lng);
  return jsonb_build_object(
    'ok', true,
    'msg', v_label || ' successfully',
    'ts', v_ts,
    'distance_km', v_dist_km
  );
end;
$$;

-- public read-only location policy (never exposes exact company coordinates)
create or replace function location_policy()
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_req_txt    text;
  v_required   boolean := true;
  v_radius_txt text;
  v_radius_km  double precision := 5;
begin
  select value into v_req_txt from settings where key = 'location_required';
  v_required := coalesce(lower(nullif(btrim(v_req_txt), '')), 'true') <> 'false';

  select value into v_radius_txt from settings where key = 'company_radius_km';
  begin
    if v_radius_txt is not null and btrim(v_radius_txt) <> '' and v_radius_txt::double precision > 0 then
      v_radius_km := v_radius_txt::double precision;
    end if;
  exception when others then
    v_radius_km := 5;
  end;

  return jsonb_build_object(
    'ok', true,
    'required', v_required,
    'radius_km', v_radius_km,
    'clock_in_only', true
  );
end;
$$;

-- look up name by staff ID (case-insensitive; PIN never exposed)
create or replace function lookup_employee(p_staff_id text)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_rec record;
begin
  -- Settle any expired shifts (>14h) immediately when anyone types their staff ID
  perform auto_clock_out_expired();

  select id, name into v_rec
  from employees
  where upper(staff_id) = upper(nullif(btrim(p_staff_id), ''))
    and active;

  if not found then
    return jsonb_build_object('ok', false, 'msg', 'Staff ID not found. Please check and try again.');
  end if;

  return jsonb_build_object('ok', true, 'id', v_rec.id, 'name', v_rec.name);
end;
$$;

-- latest clock record of a single employee (public; returns at most ONE record
-- so anonymous callers cannot enumerate anyone's full attendance history)
create or replace function my_records(p_emp_id bigint)
returns jsonb
language sql
security definer
set search_path = public
as $$
  select coalesce(
    (select jsonb_agg(jsonb_build_object('action', r.action, 'ts', r.ts, 'note', coalesce(r.note, '')))
     from (
       select action, ts, note from records
       where employee_id = p_emp_id
       order by ts desc, id desc
       limit 1
     ) r),
    '[]'::jsonb
  );
$$;

-- admin: view all records (admin PIN verified server-side)
create or replace function admin_records(p_admin_pin text, p_limit int default 500)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  perform auto_clock_out_expired();

  return jsonb_build_object('ok', true, 'records', (
    select coalesce(jsonb_agg(
      jsonb_build_object(
        'id', r.id, 'staff_id', e.staff_id, 'name', e.name,
        'labor_type', e.labor_type,
        'action', r.action, 'ts', r.ts,
        'lat', r.lat, 'lng', r.lng,
        'note', coalesce(r.note, '')
      ) order by r.ts desc, r.id desc), '[]'::jsonb)
    from (select * from records order by ts desc, id desc limit p_limit) r
    join employees e on e.id = r.employee_id
  ));
end;
$$;

-- admin: add employee (admin PIN verified server-side)
drop function if exists admin_add_employee(text, text, text, text);
drop function if exists admin_add_employee(text, text, text, text, text);
drop function if exists admin_add_employee(text, text, text, text, text, text, int);
drop function if exists admin_add_employee(text, text, text, text, text, text, int, boolean);
create or replace function admin_add_employee(
  p_admin_pin text, p_staff_id text, p_name text, p_emp_pin text,
  p_labor_type text, p_email text default null, p_lead_priority int default 999,
  p_show_in_coverage boolean default true
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin   text;
  v_labor text;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if p_staff_id is null or btrim(p_staff_id) = '' then
    return jsonb_build_object('ok', false, 'msg', 'Staff ID is required');
  end if;

  if p_name is null or btrim(p_name) = '' then
    return jsonb_build_object('ok', false, 'msg', 'Name is required');
  end if;

  v_labor := nullif(upper(btrim(coalesce(p_labor_type, ''))), '');
  if v_labor is not null and v_labor not in ('IDL', 'DL') then
    return jsonb_build_object('ok', false, 'msg', 'Labor type must be IDL or DL');
  end if;

  begin
    insert into employees(staff_id, name, pin, labor_type, email, lead_priority, show_in_coverage)
    values (
      btrim(p_staff_id), btrim(p_name), nullif(btrim(p_emp_pin), ''),
      v_labor, nullif(btrim(coalesce(p_email, '')), ''),
      coalesce(p_lead_priority, 999),
      coalesce(p_show_in_coverage, true)
    );
  exception when unique_violation then
    return jsonb_build_object('ok', false, 'msg', 'This staff ID or name already exists');
  end;

  return jsonb_build_object(
    'ok', true,
    'msg', 'Employee added: ' || btrim(p_staff_id) || ' ' || btrim(p_name)
  );
end;
$$;

-- admin: backfill a record (admin PIN verified server-side)
create or replace function admin_add_record(
  p_admin_pin text, p_emp_id bigint, p_action text, p_ts text
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
  v_ts  timestamptz;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if p_action not in ('in', 'out') then
    return jsonb_build_object('ok', false, 'msg', 'Invalid action');
  end if;

  if not exists (select 1 from employees where id = p_emp_id) then
    return jsonb_build_object('ok', false, 'msg', 'Employee not found');
  end if;

  begin
    v_ts := p_ts::timestamptz;
  exception when others then
    return jsonb_build_object('ok', false, 'msg', 'Invalid time format');
  end;

  insert into records(employee_id, action, ts, note)
  values (p_emp_id, p_action, v_ts, 'backfilled by admin');
  return jsonb_build_object('ok', true, 'msg', 'Backfill record added');
end;
$$;

-- admin: delete a clock record (admin PIN verified server-side)
create or replace function admin_delete_record(p_admin_pin text, p_record_id bigint)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if not exists (select 1 from records where id = p_record_id) then
    return jsonb_build_object('ok', false, 'msg', 'Record not found');
  end if;

  delete from records where id = p_record_id;
  return jsonb_build_object('ok', true, 'msg', 'Record deleted successfully');
end;
$$;

-- admin: update a clock record action and/or timestamp (admin PIN verified server-side)
create or replace function admin_update_record(
  p_admin_pin text, p_record_id bigint, p_action text, p_ts text
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
  v_ts  timestamptz;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if p_action not in ('in', 'out') then
    return jsonb_build_object('ok', false, 'msg', 'Invalid action');
  end if;

  if not exists (select 1 from records where id = p_record_id) then
    return jsonb_build_object('ok', false, 'msg', 'Record not found');
  end if;

  begin
    v_ts := p_ts::timestamptz;
  exception when others then
    return jsonb_build_object('ok', false, 'msg', 'Invalid time format');
  end;

  update records
  set action = p_action,
      ts = v_ts,
      note = case
        when note is null or note = '' then 'edited by admin'
        when note not like '%edited by admin%' then note || '; edited by admin'
        else note
      end
  where id = p_record_id;

  return jsonb_build_object('ok', true, 'msg', 'Record updated successfully');
end;
$$;

-- admin: list all employees including inactive (admin PIN verified server-side)
create or replace function admin_list_employees(p_admin_pin text)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  return jsonb_build_object('ok', true, 'employees', (
    select coalesce(jsonb_agg(
      jsonb_build_object(
        'id', id, 'staff_id', staff_id, 'name', name,
        'labor_type', labor_type, 'active', active,
        'email', coalesce(email, ''), 'lead_priority', lead_priority,
        'show_in_coverage', coalesce(show_in_coverage, true)
      ) order by
        case
          when upper(coalesce(labor_type, '')) = 'IDL' then 0
          when upper(coalesce(labor_type, '')) = 'DL' then 1
          else 2
        end,
        lead_priority asc,
        name asc
    ), '[]'::jsonb)
    from employees
  ));
end;
$$;

-- admin: edit employee details (admin PIN verified server-side)
drop function if exists admin_edit_employee(text, bigint, text, text, text, boolean);
drop function if exists admin_edit_employee(text, bigint, text, text, text, boolean, text, int);
drop function if exists admin_edit_employee(text, bigint, text, text, text, boolean, text, int, boolean);
create or replace function admin_edit_employee(
  p_admin_pin text, p_emp_id bigint, p_staff_id text, p_name text,
  p_labor_type text, p_active boolean,
  p_email text default null, p_lead_priority int default null,
  p_show_in_coverage boolean default null
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin   text;
  v_labor text;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if not exists (select 1 from employees where id = p_emp_id) then
    return jsonb_build_object('ok', false, 'msg', 'Employee not found');
  end if;

  if p_staff_id is null or btrim(p_staff_id) = '' then
    return jsonb_build_object('ok', false, 'msg', 'Staff ID is required');
  end if;

  if p_name is null or btrim(p_name) = '' then
    return jsonb_build_object('ok', false, 'msg', 'Name is required');
  end if;

  v_labor := nullif(upper(btrim(coalesce(p_labor_type, ''))), '');
  if v_labor is not null and v_labor not in ('IDL', 'DL') then
    return jsonb_build_object('ok', false, 'msg', 'Labor type must be IDL or DL');
  end if;

  begin
    update employees
    set staff_id         = btrim(p_staff_id),
        name             = btrim(p_name),
        labor_type       = v_labor,
        active           = coalesce(p_active, true),
        email            = nullif(btrim(coalesce(p_email, '')), ''),
        lead_priority    = coalesce(p_lead_priority, lead_priority),
        show_in_coverage = coalesce(p_show_in_coverage, show_in_coverage)
    where id = p_emp_id;
  exception when unique_violation then
    return jsonb_build_object('ok', false, 'msg', 'This staff ID or name already exists');
  end;

  return jsonb_build_object('ok', true, 'msg', 'Employee updated');
end;
$$;

-- admin: get company location used for the out-of-range check (admin PIN verified server-side)
create or replace function admin_get_location(p_admin_pin text)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin        text;
  v_lat        text;
  v_lng        text;
  v_label      text;
  v_radius_txt text;
  v_radius_km  double precision := 5;
  v_req_txt    text;
  v_required   boolean := true;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  select value into v_lat from settings where key = 'company_lat';
  select value into v_lng from settings where key = 'company_lng';
  select value into v_label from settings where key = 'company_label';
  select value into v_radius_txt from settings where key = 'company_radius_km';
  select value into v_req_txt from settings where key = 'location_required';

  begin
    if v_radius_txt is not null and btrim(v_radius_txt) <> '' and v_radius_txt::double precision > 0 then
      v_radius_km := v_radius_txt::double precision;
    end if;
  exception when others then
    v_radius_km := 5;
  end;
  v_required := coalesce(lower(nullif(btrim(v_req_txt), '')), 'true') <> 'false';

  return jsonb_build_object(
    'ok', true,
    'lat', case when v_lat is null or v_lat = '' then null else v_lat::double precision end,
    'lng', case when v_lng is null or v_lng = '' then null else v_lng::double precision end,
    'label', coalesce(v_label, ''),
    'radius_km', v_radius_km,
    'location_required', v_required
  );
end;
$$;

-- admin: set company location used for the out-of-range check (admin PIN verified server-side)
drop function if exists admin_set_location(text, double precision, double precision, text);
drop function if exists admin_set_location(text, double precision, double precision, text, double precision);
create or replace function admin_set_location(
  p_admin_pin text, p_lat double precision, p_lng double precision, p_label text,
  p_radius_km double precision default null
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin        text;
  v_radius_txt text;
  v_radius_km  double precision := 5;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if p_lat is null or p_lng is null
     or p_lat < -90 or p_lat > 90 or p_lng < -180 or p_lng > 180 then
    return jsonb_build_object('ok', false, 'msg', 'Invalid coordinates');
  end if;

  if p_radius_km is not null and (p_radius_km <= 0 or p_radius_km > 500) then
    return jsonb_build_object('ok', false, 'msg', 'Invalid radius (must be > 0 and <= 500 km)');
  end if;

  insert into settings(key, value) values
    ('company_lat', p_lat::text),
    ('company_lng', p_lng::text),
    ('company_label', coalesce(btrim(p_label), ''))
  on conflict (key) do update set value = excluded.value;

  if p_radius_km is not null then
    insert into settings(key, value) values ('company_radius_km', p_radius_km::text)
    on conflict (key) do update set value = excluded.value;
    v_radius_km := p_radius_km;
  else
    select value into v_radius_txt from settings where key = 'company_radius_km';
    begin
      if v_radius_txt is not null and btrim(v_radius_txt) <> '' and v_radius_txt::double precision > 0 then
        v_radius_km := v_radius_txt::double precision;
      end if;
    exception when others then
      v_radius_km := 5;
    end;
  end if;

  return jsonb_build_object(
    'ok', true, 'msg', 'Company location updated',
    'lat', p_lat, 'lng', p_lng, 'label', coalesce(btrim(p_label), ''),
    'radius_km', v_radius_km
  );
end;
$$;

-- admin: Clock In records outside the configured radius around the company location
-- Clock Out, backfilled, and auto clock-out records are excluded;
-- Clock In records without GPS location are treated as out of range
-- (admin PIN verified server-side; distance computed with the haversine formula)
create or replace function admin_out_of_range(p_admin_pin text, p_limit int default 500)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin        text;
  v_lat        double precision;
  v_lng        double precision;
  v_radius_txt text;
  v_radius_km  double precision := 5;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  select nullif(btrim(value), '')::double precision into v_lat from settings where key = 'company_lat';
  select nullif(btrim(value), '')::double precision into v_lng from settings where key = 'company_lng';
  if v_lat is null or v_lng is null then
    return jsonb_build_object('ok', false, 'msg', 'Company location not set');
  end if;

  select value into v_radius_txt from settings where key = 'company_radius_km';
  begin
    if v_radius_txt is not null and btrim(v_radius_txt) <> '' and v_radius_txt::double precision > 0 then
      v_radius_km := v_radius_txt::double precision;
    end if;
  exception when others then
    v_radius_km := 5;
  end;

  return jsonb_build_object('ok', true, 'radius_km', v_radius_km, 'records', (
    select coalesce(jsonb_agg(s order by s.ts desc, s.id desc), '[]'::jsonb)
    from (
      select t.*
      from (
        select r.id, e.staff_id, e.name, e.labor_type, r.action, r.ts,
               r.lat, r.lng,
               case
                 when r.lat is null or r.lng is null then null
                 else round((6371 * acos(least(1, greatest(-1,
                   sin(radians(v_lat)) * sin(radians(r.lat)) +
                   cos(radians(v_lat)) * cos(radians(r.lat)) * cos(radians(r.lng - v_lng))
                 ))))::numeric, 2)
               end as distance_km
        from records r
        join employees e on e.id = r.employee_id
        where r.action = 'in'
          and coalesce(r.note, '') not ilike '%backfilled by admin%'
          and coalesce(r.note, '') not ilike '%auto clock-out%'
      ) t
      where t.distance_km is null or t.distance_km > v_radius_km
      order by t.ts desc, t.id desc
      limit p_limit
    ) s
  ));
end;
$$;

-- admin: correct the GPS location of a single clock record (admin PIN verified server-side)
create or replace function admin_update_record_location(
  p_admin_pin text, p_record_id bigint, p_lat double precision, p_lng double precision
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if not exists (select 1 from records where id = p_record_id) then
    return jsonb_build_object('ok', false, 'msg', 'Record not found');
  end if;

  if p_lat is null or p_lng is null
     or p_lat < -90 or p_lat > 90 or p_lng < -180 or p_lng > 180 then
    return jsonb_build_object('ok', false, 'msg', 'Invalid coordinates');
  end if;

  update records set lat = p_lat, lng = p_lng where id = p_record_id;
  return jsonb_build_object('ok', true, 'msg', 'Record location updated');
end;
$$;

-- admin: get shift coverage & escalation settings (admin PIN verified server-side)
create or replace function admin_get_coverage_settings(p_admin_pin text)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  return jsonb_build_object(
    'ok', true,
    'settings', jsonb_build_object(
      'shift_day_period', coalesce((select value from settings where key = 'shift_day_period'), '08:00 – 20:00'),
      'shift_night_enabled', coalesce((select value from settings where key = 'shift_night_enabled'), 'true'),
      'shift_night_period', coalesce((select value from settings where key = 'shift_night_period'), '20:00 – 08:00'),
      'shift_target_headcount', coalesce((select value from settings where key = 'shift_target_headcount'), '0'),
      'shift_gap_details', coalesce((select value from settings where key = 'shift_gap_details'), 'N/A'),
      'escalation_name', coalesce((select value from settings where key = 'escalation_name'), 'Eric Chien'),
      'escalation_designation', coalesce((select value from settings where key = 'escalation_designation'), 'Manager'),
      'escalation_contact', coalesce((select value from settings where key = 'escalation_contact'), 'Eric_Chien@wiwynn.com'),
      'escalation_backup', coalesce((select value from settings where key = 'escalation_backup'), 'N/A')
    )
  );
end;
$$;

-- admin: save shift coverage & escalation settings (admin PIN verified server-side)
create or replace function admin_save_coverage_settings(p_admin_pin text, p_settings jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin text;
  v_key text;
  v_val text;
  v_allowed text[] := array[
    'shift_day_period',
    'shift_night_enabled',
    'shift_night_period',
    'shift_target_headcount',
    'shift_gap_details',
    'escalation_name',
    'escalation_designation',
    'escalation_contact',
    'escalation_backup'
  ];
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  foreach v_key in array v_allowed loop
    if p_settings ? v_key then
      v_val := coalesce(btrim(p_settings->>v_key), '');
      insert into settings(key, value) values (v_key, v_val)
      on conflict (key) do update set value = excluded.value;
    end if;
  end loop;

  return jsonb_build_object('ok', true, 'msg', 'Shift & coverage settings saved');
end;
$$;

-- admin: batch update employee lead_priority order (admin PIN verified server-side)
create or replace function admin_save_employee_priorities(p_admin_pin text, p_items jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_pin  text;
  v_item jsonb;
begin
  select value into v_pin from settings where key = 'admin_pin';
  if v_pin is null or p_admin_pin is distinct from v_pin then
    return jsonb_build_object('ok', false, 'msg', 'Incorrect admin PIN');
  end if;

  if p_items is null or jsonb_typeof(p_items) <> 'array' then
    return jsonb_build_object('ok', false, 'msg', 'Invalid priority list');
  end if;

  for v_item in select * from jsonb_array_elements(p_items) loop
    update employees
    set lead_priority = coalesce(nullif(btrim(v_item->>'lead_priority'), '')::int, 999)
    where id = (v_item->>'id')::bigint;
  end loop;

  return jsonb_build_object('ok', true, 'msg', 'Priority order saved');
end;
$$;

-- live Shift Coverage & Escalation board (public read-only, no PIN required)
-- Automatically assigns #1 in sorted active list (IDL > DL, then lead_priority, then name)
-- as 'Shift Lead' and all remaining on-shift personnel as 'member'.
drop function if exists shift_coverage(text);
drop function if exists shift_coverage();
create or replace function shift_coverage()
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_personnel jsonb;
begin
  perform auto_clock_out_expired();

  with active_emps as (
    select
      e.name,
      e.labor_type,
      coalesce(e.email, '') as email,
      e.lead_priority,
      r.ts as clock_in_ts,
      row_number() over (
        order by
          case
            when upper(coalesce(e.labor_type, '')) = 'IDL' then 0
            when upper(coalesce(e.labor_type, '')) = 'DL' then 1
            else 2
          end,
          e.lead_priority asc,
          e.name asc
      ) as rn
    from employees e
    join lateral (
      select r.action, r.ts
      from records r
      where r.employee_id = e.id
      order by r.ts desc, r.id desc
      limit 1
    ) r on true
    where e.active
      and coalesce(e.show_in_coverage, true)
      and r.action = 'in'
      and (now() - r.ts) <= interval '14 hours'
  )
  select coalesce(jsonb_agg(
    jsonb_build_object(
      'name', name,
      'labor_type', coalesce(labor_type, ''),
      'role', case when rn = 1 then 'Shift Lead' else 'member' end,
      'email', email,
      'clock_in_ts', clock_in_ts
    ) order by rn
  ), '[]'::jsonb)
  into v_personnel
  from active_emps;

  return jsonb_build_object(
    'ok', true,
    'server_now', now(),
    'personnel', v_personnel,
    'settings', jsonb_build_object(
      'shift_day_period', coalesce((select value from settings where key = 'shift_day_period'), '08:00 – 20:00'),
      'shift_night_enabled', coalesce((select value from settings where key = 'shift_night_enabled'), 'true'),
      'shift_night_period', coalesce((select value from settings where key = 'shift_night_period'), '20:00 – 08:00'),
      'shift_target_headcount', coalesce((select value from settings where key = 'shift_target_headcount'), '0'),
      'shift_gap_details', coalesce((select value from settings where key = 'shift_gap_details'), 'N/A'),
      'escalation_name', coalesce((select value from settings where key = 'escalation_name'), 'Eric Chien'),
      'escalation_designation', coalesce((select value from settings where key = 'escalation_designation'), 'Manager'),
      'escalation_contact', coalesce((select value from settings where key = 'escalation_contact'), 'Eric_Chien@wiwynn.com'),
      'escalation_backup', coalesce((select value from settings where key = 'escalation_backup'), 'N/A')
    )
  );
end;
$$;

-- allow anonymous calls (each function verifies permissions internally)
grant execute on function clock(bigint, text, double precision, double precision) to anon, authenticated;
grant execute on function location_policy() to anon, authenticated;
grant execute on function my_records(bigint) to anon, authenticated;
grant execute on function lookup_employee(text) to anon, authenticated;
grant execute on function admin_records(text, int) to anon, authenticated;
grant execute on function admin_add_employee(text, text, text, text, text, text, int, boolean) to anon, authenticated;
grant execute on function admin_add_record(text, bigint, text, text) to anon, authenticated;
grant execute on function admin_list_employees(text) to anon, authenticated;
grant execute on function admin_edit_employee(text, bigint, text, text, text, boolean, text, int, boolean) to anon, authenticated;
grant execute on function admin_get_location(text) to anon, authenticated;
grant execute on function admin_set_location(text, double precision, double precision, text, double precision) to anon, authenticated;
grant execute on function admin_out_of_range(text, int) to anon, authenticated;
grant execute on function admin_update_record_location(text, bigint, double precision, double precision) to anon, authenticated;
grant execute on function admin_delete_record(text, bigint) to anon, authenticated;
grant execute on function admin_update_record(text, bigint, text, text) to anon, authenticated;
grant execute on function admin_get_coverage_settings(text) to anon, authenticated;
grant execute on function admin_save_coverage_settings(text, jsonb) to anon, authenticated;
grant execute on function admin_save_employee_priorities(text, jsonb) to anon, authenticated;
grant execute on function shift_coverage() to anon, authenticated;

-- employees currently on-site: active employees whose latest record is a clock-in within 14 hours (supports cross-midnight night shifts).
-- Automatically runs auto_clock_out_expired() first so expired shifts are closed immediately.
-- Public (no PIN): only names are exposed (staff_id is omitted for privacy and security).
create or replace function active_now()
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
begin
  perform auto_clock_out_expired();

  return (
    select coalesce(jsonb_agg(jsonb_build_object('name', t.name) order by t.name), '[]'::jsonb)
    from (
      select e.name
      from employees e
      join lateral (
        select r.action, r.ts
        from records r
        where r.employee_id = e.id
        order by r.ts desc, r.id desc limit 1
      ) r on true
      where e.active
        and r.action = 'in'
        and (now() - r.ts) <= interval '14 hours'
    ) t
  );
end;
$$;
grant execute on function active_now() to anon, authenticated;
grant execute on function auto_clock_out_expired() to anon, authenticated;

-- ============================================================
-- Optional: Automated background cron (runs every 10 min)
-- If pg_cron is enabled in your Supabase project, run the lines below in SQL Editor:
--
-- create extension if not exists pg_cron;
-- select cron.schedule(
--   'auto-clock-out-14h-job',
--   '*/10 * * * *',
--   $$select auto_clock_out_expired()$$
-- );
-- ============================================================

-- ============================================================
-- Last step: set your admin PIN (replace 123456 with your own),
-- run the line below separately in the SQL Editor:
--
-- insert into settings(key, value) values ('admin_pin', '123456')
--   on conflict (key) do update set value = excluded.value;
-- ============================================================
