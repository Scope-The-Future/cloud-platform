# MinIO menu seed

The repository does not include image binaries. The seed file contains image
keys, so `seed_minio.py` creates one object per key in the `menu-assets`
bucket. Missing files are represented by a valid 1x1 PNG placeholder. Existing
MinIO objects are not overwritten.

Run it from the `restaurant-menu-service` directory:

```bash
python scripts/seed_minio.py /path/to/seed_data.json \
  --minio-endpoint http://localhost:9000 \
  --access-key minioadmin \
  --secret-key minioadmin
```

Pass `--image-dir` to use real files. The script matches each `ImageKey` by
basename, for example `dishes/borscht.jpg` uses `--image-dir/borscht.jpg`.

To also create `menu_images` bindings, pass the point UUID and a database URL:

```bash
python scripts/seed_minio.py /path/to/seed_data.json \
  --point-id 00000000-0000-0000-0000-000000000000 \
  --database-url 'postgresql://app:password@localhost:5432/restaurant_menu' \
  --minio-endpoint http://localhost:9000 \
  --access-key minioadmin \
  --secret-key minioadmin
```

Bindings are required for the menu API to resolve image URLs: it looks them up
through `menu_images`, not by reading MinIO objects directly. Existing
bindings are not overwritten.
