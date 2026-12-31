from pathlib import Path
import zipfile
from tqdm import tqdm

data_dir = Path("./data")

zip_files = list(data_dir.glob("*.zip"))
total_zips = len(zip_files)

for zip_index, zip_file in enumerate(zip_files, start=1):
    output_dir = zip_file.with_suffix("")
    output_dir.mkdir(exist_ok=True)

    print(f"\nZIP file {zip_index}/{total_zips}: {zip_file.name}")

    with zipfile.ZipFile(zip_file, "r") as z:
        files = z.infolist()

        for file in tqdm(
            files,
            desc=f"[{zip_index}/{total_zips}] {zip_file.name}",
            unit="file"
        ):
            z.extract(file, output_dir)

print("\nAll ZIP files extracted.")
