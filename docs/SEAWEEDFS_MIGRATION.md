# Garage → SeaweedFS migration

The repo's S3 object storage moves from [Garage](https://garagehq.deuxfleurs.fr/)
to [SeaweedFS](https://github.com/seaweedfs/seaweedfs). The image is
`chrislusf/seaweedfs:4.48`, run as a single-node `weed server -s3`.

**Why:** Garage is AGPL-3.0, which the project's license policy excludes.
SeaweedFS is Apache-2.0. txwtf itself is unchanged: it talks plain S3 through
aioboto3 (put/get/head/delete and presigned GET URLs), configured by the
same `TXWTF_STORAGE_S3_*` variables.

## Does this deployment need it?

Most likely not.

- tx.wtf production (cfos-00) and ncviz (cfos-01) deploy with
  `scripts/auto-deploy.sh`. That script uses only
  `docker-compose.production.yml`, which stores uploads on the filesystem
  (`TXWTF_STORAGE_PATH`). They never ran Garage.
- You need this guide only if a deployment ran
  `docker-compose.production-garage.yml` (`deploy-production.sh --with-garage`),
  or points `TXWTF_STORAGE_S3_ENDPOINT_URL` at a Garage server.

To check:

```bash
docker ps -a --format '{{.Names}}  {{.Image}}' | grep -i garage
docker exec txwtf-prod-backend sh -c 'echo "$TXWTF_STORAGE_BACKEND $TXWTF_STORAGE_S3_ENDPOINT_URL $TXWTF_STORAGE_S3_BUCKET"'
```

There is no automatic data move. Copying objects between two stores is a
maintenance-window job you run by hand, with the steps below.

## What has to carry over

The backend records each upload by bucket-relative key
(`userfile.storage_key`, plus `preview_storage_key`). Copying every object
under the same key into a bucket with the same name is therefore enough.
Use rclone's `--metadata` flag so `Content-Type` and the `x-amz-meta-*` user
metadata come along.

**Tool:** [rclone](https://rclone.org/) (MIT), run as `rclone/rclone:1.75.1`
on the compose network so it can reach both `garage:3900` and
`seaweedfs:8333`. Do not use MinIO's `mc`, which is AGPL-3.0.

## Procedure

Run every command below inside the host or LXC that runs the stack, from the
repo checkout (`cd /root/txwtf` or wherever it lives). Shell variables do not
carry over between separate `lxc exec` calls.

1. **Before updating the code, record the Garage side.** From
   `.env.production`, note `GARAGE_ACCESS_KEY`, `GARAGE_SECRET_KEY` and
   `GARAGE_BUCKET_NAME` (default `txwtf-uploads`). Also take a database
   backup: `./scripts/deploy-production.sh --backup`.

2. **Update the code and set up SeaweedFS next to Garage.**

   ```bash
   git pull     # or check out the release that has this change
   ./scripts/deploy-production.sh --init-seaweedfs
   ```

   `--init-seaweedfs` does four things:

   - generates `TXWTF_STORAGE_S3_ACCESS_KEY`/`_SECRET_KEY` into
     `.env.production`, if they are not there yet;
   - writes `seaweedfs/s3.production.json`;
   - starts `txwtf-prod-seaweedfs`;
   - creates the bucket named by `TXWTF_STORAGE_S3_BUCKET`.

   Set `TXWTF_STORAGE_S3_BUCKET` to the Garage bucket name first if it was
   not `txwtf-uploads`.

   The Garage container keeps running: compose leaves services that vanished
   from the files alone unless you pass `--remove-orphans`. Do not pass it
   yet.

3. **Stop writes.** Stop the backend so nothing uploads during the copy:

   ```bash
   docker stop txwtf-prod-backend
   ```

4. **Copy.** Put both key pairs in a throwaway env file, so they stay off the
   command line, and sync. `NET` is the compose network that both containers
   are on; `docker network ls` shows it, usually `<project>_txwtf-prod`.

   ```bash
   NET=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}' txwtf-prod-seaweedfs)
   docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' txwtf-prod-garage   # must include $NET
   set -a; . ./.env.production; set +a
   umask 077; cat > /tmp/rclone.env <<EOF
   RCLONE_CONFIG_GARAGE_TYPE=s3
   RCLONE_CONFIG_GARAGE_PROVIDER=Other
   RCLONE_CONFIG_GARAGE_ENDPOINT=http://garage:3900
   RCLONE_CONFIG_GARAGE_REGION=garage
   RCLONE_CONFIG_GARAGE_ACCESS_KEY_ID=${GARAGE_ACCESS_KEY}
   RCLONE_CONFIG_GARAGE_SECRET_ACCESS_KEY=${GARAGE_SECRET_KEY}
   RCLONE_CONFIG_SWFS_TYPE=s3
   RCLONE_CONFIG_SWFS_PROVIDER=SeaweedFS
   RCLONE_CONFIG_SWFS_ENDPOINT=http://seaweedfs:8333
   RCLONE_CONFIG_SWFS_REGION=us-east-1
   RCLONE_CONFIG_SWFS_ACCESS_KEY_ID=${TXWTF_STORAGE_S3_ACCESS_KEY}
   RCLONE_CONFIG_SWFS_SECRET_ACCESS_KEY=${TXWTF_STORAGE_S3_SECRET_KEY}
   EOF
   B=${GARAGE_BUCKET_NAME:-txwtf-uploads}
   docker run --rm --network "$NET" --env-file /tmp/rclone.env rclone/rclone:1.75.1 \
       sync "garage:$B" "swfs:$B" --metadata --checksum --transfers 8 --stats-one-line -v
   ```

5. **Verify.**

   ```bash
   docker run --rm --network "$NET" --env-file /tmp/rclone.env rclone/rclone:1.75.1 \
       check "garage:$B" "swfs:$B" --one-way
   docker run --rm --network "$NET" --env-file /tmp/rclone.env rclone/rclone:1.75.1 size "garage:$B"
   docker run --rm --network "$NET" --env-file /tmp/rclone.env rclone/rclone:1.75.1 size "swfs:$B"
   ```

   - `check` must report `0 differences found`. It compares sizes and MD5
     hashes. txwtf writes every object with a single `PutObject`, so ETags
     are MD5 on both sides.
   - The two `size` outputs must match.
   - Spot-check one object's metadata:
     `rclone lsjson --metadata "swfs:$B/<key>"`. The copy carries the
     original `Content-Type` and `x-amz-meta-*` keys. rclone also adds its
     own `mtime`/`btime` keys, which txwtf ignores.

   A dry run of steps 4–5 against Garage v1.0.0 → SeaweedFS 4.48 passed.
   It covered objects written by txwtf's `S3StorageBackend`, including a key
   with a space in it, user metadata, and a 1 MiB binary. After the copy:
   `check` reported 0 differences, the sizes matched, and the sha256,
   `Content-Type` and metadata read back through `S3StorageBackend` were
   identical.

6. **Switch the backend to SeaweedFS.**

   ```bash
   ./scripts/deploy-production.sh --with-seaweedfs
   ```

   Then open a few existing attachments and upload a new one.

   About `userfile.cached_url`: it holds whatever `store()` returned at upload
   time. Two cases:

   - With `TXWTF_STORAGE_S3_PUBLIC_URL` set, the value is that prefix plus the
     key. It keeps working if the same public URL now fronts SeaweedFS.
   - Otherwise it is a presigned Garage URL. Those expired an hour after
     upload anyway.

   Optionally, clear URLs that point at the old endpoint, so the app falls
   back to building a URL from the key. Count them first:

   ```sql
   SELECT count(*) FROM userfile WHERE cached_url LIKE 'http://garage:3900/%';
   UPDATE userfile SET cached_url = NULL, cached_url_expires = NULL
    WHERE cached_url LIKE 'http://garage:3900/%';
   ```

7. **Clean up.** Run `rm -f /tmp/rclone.env`.

## Rollback

Until you remove Garage, nothing has been deleted from it.

1. Stop the backend.
2. Check out the previous release, which still has
   `docker-compose.production-garage.yml`.
3. Restore the `GARAGE_*` lines in `.env.production` if you removed them.
4. Run
   `docker compose -f docker-compose.production.yml -f docker-compose.production-garage.yml --env-file .env.production up -d`.

Uploads made on SeaweedFS after the switch exist only there. Copy them back
first with the same rclone commands, with source and destination swapped
(`sync "swfs:$B" "garage:$B"`).

## Removing Garage

When you no longer need a rollback:

```bash
docker stop txwtf-prod-garage && docker rm txwtf-prod-garage
docker volume rm txwtf-prod-garage-meta txwtf-prod-garage-data   # deletes the old copy
```

Remove the `GARAGE_*` lines from `.env.production`.
