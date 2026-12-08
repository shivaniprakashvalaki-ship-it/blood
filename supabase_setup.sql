-- Run ONCE in Supabase Dashboard -> SQL Editor (project hlmlxhkwppeqizzdipax). Safe to re-run.
-- Creates the public-read bucket used for hospital licence documents, restricted to 2 MB PDF/JPG/PNG.
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('hospital-docs', 'hospital-docs', true, 2097152, array['application/pdf', 'image/jpeg', 'image/png'])
on conflict (id) do update
  set public = excluded.public, file_size_limit = excluded.file_size_limit, allowed_mime_types = excluded.allowed_mime_types;

-- The publishable key may only INSERT into this bucket (no listing, no overwrite).
drop policy if exists "bloodconnect anon upload" on storage.objects;
create policy "bloodconnect anon upload" on storage.objects
  for insert to anon with check (bucket_id = 'hospital-docs');

-- OPTIONAL: lets the app erase a hospital's document when the account is deleted or the file is replaced.
-- Trade-off: anyone who knows an object's (unguessable) name could delete it. Skip it if you disagree;
-- the app still works, old documents simply stay in the bucket until you remove them in the dashboard.
drop policy if exists "bloodconnect anon delete" on storage.objects;
create policy "bloodconnect anon delete" on storage.objects
  for delete to anon using (bucket_id = 'hospital-docs');
