# MinIO menu seed

The repository does not include image binaries. The seed file contains image
keys, so `seed_minio.py` creates one object and one `menu_images` binding per
key. Missing files are represented by a valid 1x1 PNG placeholder. Existing
MinIO objects and database bindings are not overwritten.

Run it from the `restaurant-menu-service` directory after the service database
has been migrated:

```bash
python scripts/seed_minio.py /path/to/seed_data.json \
  --point-id 00000000-0000-0000-0000-000000000000 \
  --database-url 'postgresql://app:password@localhost:5432/restaurant_menu' \
  --minio-endpoint http://localhost:9000 \
  --access-key minioadmin \
  --secret-key minioadmin
```

Pass `--image-dir` to use real files. The script matches each `ImageKey` by
basename, for example `dishes/borscht.jpg` uses `--image-dir/borscht.jpg`.
