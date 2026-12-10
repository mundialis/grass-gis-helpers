#!/usr/bin/env python3
#
############################################################################
#
# MODULE:      data_import.py
# AUTHOR(S):   Anika Weinmann, Julia Haas
#
# PURPOSE:     functions for the local data import
# COPYRIGHT:   (C) 2024 by mundialis GmbH & Co. KG and the GRASS
#              Development Team
#
# SPDX-FileCopyrightText: 2024 Anika Weinmann, Julia Haas
# SPDX-FileCopyrightText: 2024 mundialis GmbH & Co. KG and the GRASS
#                         Development Team
# SPDX-License-Identifier: GPL-3.0-or-later
#
############################################################################

# pylint: disable=C0302

import glob
import os
import pathlib
import subprocess
from subprocess import PIPE
import time
import urllib.error
import wget

import grass.script as grass

from .cleanup import general_cleanup
from .general import communicate_grass_command
from .raster import rename_raster
from .vector import patch_vectors

# For region growing for interpolation
# Note: assuming maximal lanczos resampling, with 25 pixel neighborhood
# see: https://grass.osgeo.org/grass-stable/manuals/r.resamp.interp.html
GROW_PX = 25


def download_and_import_tindex(
    tindex_url,
    output,
    download_dir,
    max_retries=5,
):
    """Download and import tile index from url.

    Args:
        tindex_url (str): URL of tile index
        output (str): The output name for the tile index
        download_dir (str): The directory where the data should be downloaded
        max_retries (int): Maximum number of retries for downloading the data

    """
    cur_dir = os.getcwd()
    zip_name = os.path.basename(tindex_url)
    tindex_gpkg = zip_name.replace(".gz", "")
    try:
        os.chdir(download_dir)
        # download data
        for attempt in range(max_retries):
            try:
                wget.download(tindex_url, zip_name, bar=None)
                grass.message(_("Tindex download was successful."))
                break
            except (urllib.error.URLError, urllib.error.HTTPError):
                wait_time = 5 * (2**attempt)
                if attempt == max_retries - 1:
                    raise
                grass.warning(
                    _(
                        "Tindex download was not successful. Retry attempt"
                        f" {attempt + 1}/{max_retries}"
                        f" in {wait_time} seconds.",
                    ),
                )
                time.sleep(wait_time)
        # unzip tindex
        os.system(f"gunzip {zip_name}")

        # import data
        grass.run_command(
            "v.import",
            input=tindex_gpkg,
            output=output,
            extent="region",
            overwrite=True,
            quiet=True,
        )
    finally:
        for rm_file in [zip_name, tindex_gpkg]:
            if os.path.isfile(rm_file):
                os.remove(rm_file)
        os.chdir(cur_dir)


def get_list_of_tindex_locations(tindex, aoi=None, column="location"):
    """Select the locations of the tindex which overlap with the AOI or the
    current region.

    Args:
        tindex (str): Name of the tindex vector map
        aoi (str): Name of the AOI vector map
        column (str): Name of the attribute column to read from the tindex
                      (e.g. a download URL, or an ID); defaults to "location"
    Returns:
        (list): List with column values of tindex features which overlap with
                the AOI or the current region

    """
    tindex_clipped = f"clipped_tindex_vect_{grass.tempname(8)}"
    curr_res = grass.region()["nsres"]
    aoi_buf = f"buffered_aoi_{grass.tempname(8)}"
    orig_region = f"orig_region_{grass.tempname(8)}"
    # grow region because of interpolation
    if aoi:
        grass.run_command(
            "v.buffer",
            input=aoi,
            output=aoi_buf,
            distance=curr_res * GROW_PX,
            quiet=True,
        )
    else:
        grass.run_command(
            "g.region",
            save=orig_region,
        )
        grass.run_command(
            "g.region",
            grow=GROW_PX,
        )

    # clip tindex to buffered AOI or grown current region
    try:
        v_clip_kwargs = {
            "input": tindex,
            "output": tindex_clipped,
            "flags": "",
            "quiet": True,
        }
        if aoi:
            v_clip_kwargs["clip"] = aoi_buf
            v_clip_kwargs["flags"] += "d"
        else:
            v_clip_kwargs["flags"] += "r"
        grass.run_command("v.clip", **v_clip_kwargs)
        tiles = [
            val[0]
            for val in grass.vector_db_select(
                tindex_clipped,
                columns=column,
            )["values"].values()
        ]
    finally:
        general_cleanup(
            orig_region=orig_region,
            rm_vectors=[tindex, tindex_clipped, aoi_buf],
        )
    return tiles


def get_files_from_tindices(tindices, aoi=None):
    """Get the files from the tindices which overlap with the AOI or the
    current region.

    Args:
        tindices (list): List of tindex vector maps
        aoi (str): Name of the AOI vector map
    Returns:
        (list): List with files which overlap with the AOI or the current region

    """
    files = []
    for tindex in tindices:
        if aoi:
            orig_region = f"orig_region_{grass.tempname(8)}"
            grass.run_command(
                "g.region",
                save=orig_region,
            )
            grass.run_command(
                "g.region",
                vector=aoi,
                flags="a",
                quiet=True,
            )
        tindex_vect = os.path.basename(tindex).replace(".gpkg", "")
        grass.run_command(
            "v.import",
            input=tindex,
            output=tindex_vect,
            extent="region",
            overwrite=True,
            quiet=True,
        )
        if aoi:
            general_cleanup(orig_region=orig_region)
        try:
            tiles = get_list_of_tindex_locations(tindex_vect, aoi)
            # check if tiles path is absolute
            if not pathlib.Path(tiles[0]).is_absolute():
                tiles = [
                    os.path.join(pathlib.Path(tindex).parent, tile)
                    for tile in tiles
                ]
        except Exception:
            tiles = []
        files.extend(tiles)
    return files


def import_local_raster_data(
    aoi,
    basename,
    local_data_dir,
    all_raster,
    rm_rasters,
    rm_groups=None,
    band_dict=None,
):
    """Import local raster data with native resolution.
    Where a VRT or TIFs or JP2 are given in the directory of "local_data_dir".
    If a *index*.gpkg file is available in the directory, the raster files will
    be imported based on the tile index and the AOI.


    Args:
        aoi (str): Vector map with area of interest
        basename (str): Basename for imported rasters
        local_data_dir (str): Path to local data directory with VRT or TIF
                              files inside
        all_raster (list/dict): Empty list/dictionary where the imported rasters
                                will be appended
        rm_rasters (list): List with rasters which should be removed
        rm_groups (list): List with groups which should be removed (optional)
        band_dict (dict): Dictionary with band number and names, if none only
                          one band should be in the files which should be
                          imported; e.g. for DOP import band_dict = {
                              1: "red", 2: "green", 3: "blue", 4: "nir"
                          }

    Returns:
        imported_local_data (bool): True if local data imported, otherwise
                                    False

    """
    grass.message(_("Importing local raster data..."))
    # save current region to reset it after import
    orig_region = f"orig_region_{grass.tempname(8)}"
    grass.run_command("g.region", save=orig_region, quiet=True)

    imported_local_data = False
    if band_dict is None:
        band_dict = {"": ""}
    # get files from tile index if available, otherwise get all files from
    # local_data_dir
    tindex_files = glob.glob(
        os.path.join(local_data_dir, "**", "*index*.gpkg"),
        recursive=True,
    )
    if tindex_files:
        raster_files = get_files_from_tindices(tindex_files, aoi)
    else:
        # get files (VRT if available otherwise TIF)
        raster_files = glob.glob(
            os.path.join(local_data_dir, "**", "*.vrt"),
            recursive=True,
        )
        if not raster_files:
            raster_files = glob.glob(
                os.path.join(local_data_dir, "**", "*.tif"),
                recursive=True,
            )
        if not raster_files:
            raster_files = glob.glob(
                os.path.join(local_data_dir, "**", "*.jp2"),
                recursive=True,
            )

    # get current region
    cur_reg = grass.region()
    ns_res = cur_reg["nsres"]
    ew_res = cur_reg["ewres"]
    # import data for AOI
    # TODO parallelize local data import for multi TIFs/VRTs
    for i, raster_file in enumerate(raster_files):
        # set aoi if it is given with current resolution
        if aoi and aoi != "":
            grass.run_command(
                "g.region",
                vector=aoi,
                nsres=ns_res,
                ewres=ew_res,
                flags="a",
                quiet=True,
            )
        # grow region because of interpolation
        grass.run_command("g.region", grow=GROW_PX, quiet=True)
        # Import data
        name = f"{basename}_{i}"
        kwargs = {
            "input": raster_file,
            "output": name,
            "extent": "region",
            "quiet": True,
            "overwrite": True,
        }
        r_import = communicate_grass_command("r.import", **kwargs)
        if rm_groups is not None:
            rm_groups.append(name)
        err_m1 = "Input raster does not overlap current computational region."
        err_m2 = "already exists and will be overwritten"
        war_m3 = "Memory not allocated"
        stderr_val = r_import[1]
        if isinstance(stderr_val, bytes):
            stderr_val = stderr_val.decode()
        if err_m1 in stderr_val:
            continue
        if err_m2 in stderr_val or (
            war_m3 in stderr_val and "Warning" in stderr_val
        ):
            pass
        elif stderr_val != "":
            grass.fatal(_(stderr_val))
        all_imported_rast = list(
            grass.parse_command(
                "g.list",
                type="raster",
                pattern=f"{name}*",
            ).keys(),
        )

        # rename bands if necessary
        for idx, (band_num, band) in enumerate(band_dict.items()):
            band_name_old = f"{name}.{band_num}" if band_num != "" else name
            band_name_new = f"{name}.{band}" if band_num != "" else name
            # If band_dict given, append all original imported rasters once
            # (including renamed (band_name_old),
            # and not needed/used bands at all)
            if band_name_new != band_name_old and idx == 0:
                rm_rasters.extend(all_imported_rast)
            if band_name_old != band_name_new:
                rename_raster(band_name_old, band_name_new)
            if isinstance(all_raster, dict):
                all_raster[band].append(band_name_new)
            else:
                all_raster.append(band_name_new)

    # check if all bands have at least one input raster
    if isinstance(all_raster, dict):
        if all([len(val) > 0 for band, val in all_raster.items()]):
            imported_local_data = True
    elif len(all_raster) > 0:
        imported_local_data = True

    # reset region
    general_cleanup(orig_region=orig_region)

    return imported_local_data


def get_xyz_file_infos(xyz_file, separator="space", skip=0):
    """Get the infos of a XYZ file to resolution, bounding box and pixelcenter.

    Args:
        xyz_file (str): XYZ file path to import
        separator (str): Separator of XYZ file; default is "space"
        skip (int): Number of rows to skip within XYZ file
    Returns:
        res (float): Resolution of the XYZ file
        xyz_reg (dict): Dictionary with region of the XYZ file
        shift_needed (bool): Boolean if the XYZ file hat to be shifted

    """
    gdalinfo_cmd = ["gdalinfo", xyz_file]
    process = subprocess.Popen(gdalinfo_cmd, stdout=PIPE, stderr=PIPE)
    stdout = process.communicate()[0].decode("utf-8").strip()
    # output vom ogrinfo:
    # z.B.: Pixel Size = (1.000000000000000,1.000000000000000)
    res = float(stdout.split("Pixel Size = (")[1].split(",")[0])
    # get bbox
    bbox_x1 = float(
        stdout.split("Upper Left")[1].replace("(", "").split(",")[0].strip(),
    )
    bbox_x2 = float(
        stdout.split("Upper Right")[1].replace("(", "").split(",")[0].strip(),
    )
    bbox_y1 = float(
        stdout.split("Upper Left")[1].split(",")[1].split(")")[0].strip(),
    )
    bbox_y2 = float(
        stdout.split("Lower Left")[1].split(",")[1].split(")")[0].strip(),
    )
    # check if shift is needed
    # The shift is only needed if the bbox does not contain the pixel centers
    # (in the bbox the half of the resolution could be seen)
    shift_needed = True
    half_res = res / 2.0
    if (
        bbox_x1 % res != half_res
        and bbox_x2 % res != half_res
        and bbox_y1 % res != half_res
        and bbox_y2 % res != half_res
    ):
        shift_needed = False
    # get region to xyz file
    xyz_reg_str = grass.read_command(
        "r.in.xyz",
        output="dummy",
        input=xyz_file,
        flags="sg",
        separator=separator,
        skip=skip,
    )
    xyz_reg = {
        item.split("=")[0]: float(item.split("=")[1])
        for item in xyz_reg_str.strip().split(" ")
    }
    xyz_reg["n"] += half_res
    xyz_reg["s"] -= half_res
    xyz_reg["w"] -= half_res
    xyz_reg["e"] += half_res
    return res, xyz_reg, shift_needed


def import_single_local_xyz_file(
    xyz_file,
    output,
    use_cur_reg=False,
    separator="space",
    skip=0,
):
    """Import single XYZ file.

    Args:
        xyz_file (str): XYZ file path to import
        output (str): Output raster file name
        use_cur_reg (bool): If True the XYZ file will only be imported if it
                            overlaps with the current region, otherwise it
                            will not be imported
        separator (str): Separator of XYZ file; default is "space"
        skip (int): Number of rows to skip within XYZ file
    Returns:
        output (str): If the output is imported, otherwise return None

    """
    # save current region to reset it after import
    orig_region = f"orig_region_{grass.tempname(8)}"
    grass.run_command("g.region", save=orig_region, quiet=True)

    res, xyz_reg, shift_needed = get_xyz_file_infos(
        xyz_file,
        separator=separator,
        skip=skip,
    )
    # check if aoi overlaps
    if use_cur_reg:
        cur_reg = grass.region()
        if (
            cur_reg["e"] < xyz_reg["w"]
            or xyz_reg["e"] < cur_reg["w"]
            or cur_reg["n"] < xyz_reg["s"]
            or xyz_reg["n"] < cur_reg["s"]
        ):
            return None
    # set region
    grass.run_command(
        "g.region",
        n=xyz_reg["n"],
        s=xyz_reg["s"],
        w=xyz_reg["w"],
        e=xyz_reg["e"],
        res=res,
    )
    if use_cur_reg:
        while (cur_reg["n"] + res) < xyz_reg["n"]:
            grass.run_command("g.region", n=f"n-{res}")
            xyz_reg["n"] -= res
        while (cur_reg["s"] - res) > xyz_reg["s"]:
            grass.run_command("g.region", s=f"s+{res}")
            xyz_reg["s"] += res
        while (cur_reg["e"] + res) < xyz_reg["e"]:
            grass.run_command("g.region", e=f"e-{res}")
            xyz_reg["e"] -= res
        while (cur_reg["w"] - res) > xyz_reg["w"]:
            grass.run_command("g.region", w=f"w+{res}")
            xyz_reg["w"] += res
    # import data
    grass.run_command(
        "r.in.xyz",
        input=xyz_file,
        output=output,
        method="mean",
        separator=separator,
        skip=skip,
        quiet=True,
        overwrite=True,
    )
    # shift data if needed
    if shift_needed:
        grass.run_command(
            "g.region",
            n=f"n+{res / 2.0}",
            s=f"s+{res / 2.0}",
            w=f"w+{res / 2.0}",
            e=f"e+{res / 2.0}",
            res=res,
        )
        grass.run_command("r.region", map=output, flags="c")
    # reset region
    general_cleanup(orig_region=orig_region)
    return output


def import_local_xyz_files(
    aoi,
    basename,
    local_data_dir,
    all_raster,
):
    """Import local XYZ raster data.  XYZ files which are inside the
    directory of "local_data_dir" will be imported for the AOI.
    If a *index*.gpkg file is available in the directory, the XYZ files will
    be imported based on the tile index and the AOI.

    Args:
        aoi (str): Vector map with area of interest
        basename (str): Basename for imported rasters
        local_data_dir (str): Path to local data directory with XYZ files
        all_raster (list/dict): empty list/dictionary where the imported rasters
                                will be appended
    Returns:
        imported_local_data (bool): True if local data imported, otherwise False

    """
    grass.message(_("Importing local XYZ data..."))
    imported_local_data = False

    # save current region to reset it after import
    orig_region = f"orig_region_{grass.tempname(8)}"
    grass.run_command("g.region", save=orig_region, quiet=True)

    # get files from tile index if available, otherwise get all files from
    # local_data_dir
    tindex_files = glob.glob(
        os.path.join(local_data_dir, "**", "*index*.gpkg"),
        recursive=True,
    )
    if tindex_files:
        xyz_files = get_files_from_tindices(tindex_files, aoi)
    else:
        # get XYZ files
        xyz_files = glob.glob(
            os.path.join(local_data_dir, "**", "*.xyz"),
            recursive=True,
        )

    # import data for AOI
    # TODO parallelize local data import
    # get current region
    cur_reg = grass.region()
    ns_res = cur_reg["nsres"]
    ew_res = cur_reg["ewres"]
    for i, xyz_file in enumerate(xyz_files):
        # set aoi if it is given with current resolution
        if aoi and aoi != "":
            grass.run_command(
                "g.region",
                vector=aoi,
                nsres=ns_res,
                ewres=ew_res,
                flags="a",
                quiet=True,
            )
        # grow region because of interpolation
        grass.run_command("g.region", grow=GROW_PX, quiet=True)
        # Import data
        name = f"{basename}_{i}"
        name = import_single_local_xyz_file(xyz_file, name, True)
        if name:
            all_raster.append(name)
            grass.message(
                _(f"XYZ file <{os.path.basename(xyz_file)}> imported."),
            )
    # check if raster were imported
    if len(all_raster) > 0:
        imported_local_data = True
    # reset region
    general_cleanup(orig_region=orig_region)
    return imported_local_data


def import_single_local_las_file(
    las_file,
    output,
    res,
    use_cur_reg=False,
):
    """Import single las/laz file.

    Args:
        las_file (str): las/laz file path to import
        output (str): Output raster file name
        res (float): resolution to import
        use_cur_reg (bool): If True the las/laz file will only be imported if
                            it overlaps with the current region, otherwise it
                            will not be imported
    Returns:
        output (str): If the output is imported, otherwise return None

    """
    # save current region to reset it after import
    orig_region = f"orig_region_{grass.tempname(8)}"
    grass.run_command("g.region", save=orig_region, quiet=True)

    r_in_pdal_kwargs = {
        "input": las_file,
        "output": output,
        "resolution": res,
        "type": "FCELL",
        "method": "percentile",
        "pth": 95,
        "quiet": True,
        "overwrite": True,
        "flags": "og",
    }
    reg_extent_laz = grass.parse_command(
        "r.in.pdal",
        **r_in_pdal_kwargs,
    )
    reg_laz_split = reg_extent_laz["n"].split(" ")
    las_reg = {
        "n": round(float(reg_laz_split[0]) / res) * res,
        "s": round(float(reg_laz_split[1].replace("s=", "")) / res) * res,
        "e": round(float(reg_laz_split[2].replace("e=", "")) / res) * res,
        "w": round(float(reg_laz_split[3].replace("w=", "")) / res) * res,
    }
    # check if aoi overlaps
    if use_cur_reg:
        cur_reg = grass.region()
        if (
            cur_reg["e"] < las_reg["w"]
            or las_reg["e"] < cur_reg["w"]
            or cur_reg["n"] < las_reg["s"]
            or las_reg["n"] < cur_reg["s"]
        ):
            return None
    if use_cur_reg:
        las_reg["n"] = min(las_reg["n"], cur_reg["n"])
        las_reg["s"] = max(las_reg["s"], cur_reg["s"])
        las_reg["e"] = min(las_reg["e"], cur_reg["e"])
        las_reg["w"] = max(las_reg["w"], cur_reg["w"])
    # set region
    grass.run_command(
        "g.region",
        n=las_reg["n"],
        s=las_reg["s"],
        w=las_reg["w"],
        e=las_reg["e"],
        res=res,
        flags="a",
    )
    r_in_pdal_kwargs["flags"] = "o"
    grass.run_command("r.in.pdal", **r_in_pdal_kwargs)

    # reset region
    general_cleanup(orig_region=orig_region)
    return output


def import_local_las_files(
    aoi,
    basename,
    local_data_dir,
    all_raster,
):
    """Import local las/laz raster data.

    las/laz files which are inside the directory of "local_data_dir"
    will be imported for the AOI. If a *index*.gpkg file is available in the
    directory, the las/laz files will be imported based on the tile index and
    the AOI.

    Args:
        aoi (str): Vector map with area of interest
        basename (str): Basename for imported rasters
        local_data_dir (str): Path to local data directory with las/laz files
        all_raster (list/dict): empty list/dictionary where the imported
                                rasters will be appended
    Returns:
        imported_local_data (bool): True if local data imported otherwise False

    """
    grass.message(_("Importing local las/laz data..."))
    imported_local_data = False

    # save current region to reset it after import
    orig_region = f"orig_region_{grass.tempname(8)}"
    grass.run_command("g.region", save=orig_region, quiet=True)

    # get files from tile index if available, otherwise get all files from
    # local_data_dir
    tindex_files = glob.glob(
        os.path.join(local_data_dir, "**", "*index*.gpkg"),
        recursive=True,
    )
    if tindex_files:
        las_files = get_files_from_tindices(tindex_files, aoi)
    else:
        # get las/laz files
        las_files = glob.glob(
            os.path.join(local_data_dir, "**", "*.las"),
            recursive=True,
        )
        if not las_files:
            las_files = glob.glob(
                os.path.join(local_data_dir, "**", "*.laz"),
                recursive=True,
            )

    # import data for AOI
    # TODO parallelize local data import
    # get current region
    cur_reg = grass.region()
    ns_res = cur_reg["nsres"]
    ew_res = cur_reg["ewres"]
    for i, las_file in enumerate(las_files):
        # set aoi if it is given with current resolution
        if aoi and aoi != "":
            grass.run_command(
                "g.region",
                vector=aoi,
                nsres=ns_res,
                ewres=ew_res,
                flags="a",
                quiet=True,
            )
        # grow region because of interpolation
        grass.run_command("g.region", grow=GROW_PX, quiet=True)
        # Import data
        name = f"{basename}_{i}"
        name = import_single_local_las_file(las_file, name, ns_res, True)
        if name:
            all_raster.append(name)
            grass.message(
                _(f"las/laz file <{os.path.basename(las_file)}> imported."),
            )
    # check if raster were imported
    if len(all_raster) > 0:
        imported_local_data = True
    # reset region
    general_cleanup(orig_region=orig_region)
    return imported_local_data


def import_local_vector_data(aoi_map, local_data_dir, rm_vectors, output):
    """Import vector data from local file path.

    Args:
        aoi_map (str): Name of vector map defining AOI
        local_data_dir (str): Path to local data
        rm_vectors (list): List with vectors that should be removed
        output (str): Output map

    Returns:
        imported_local_data (bool): True if local data imported, otherwise False

    """
    imported_local_data = False
    # save current region to reset it after import
    orig_region = f"orig_region_{grass.tempname(8)}"
    grass.run_command("g.region", save=orig_region, quiet=True)
    # get files (GPKG or SHP)
    files = glob.glob(
        os.path.join(local_data_dir, "**", "*.gpkg"),
        recursive=True,
    )
    shp_files = glob.glob(
        os.path.join(local_data_dir, "**", "*.shp"),
        recursive=True,
    )
    files.extend(shp_files)
    # import data for AOI
    imported_list = []
    for i, file in enumerate(files):
        if aoi_map:
            grass.run_command(
                "g.region",
                vector=aoi_map,
                quiet=True,
            )
        grass.run_command(
            "v.import",
            input=file,
            output=f"{output}_{i}",
            extent="region",
            quiet=True,
        )
        imported_list.append(f"{output}_{i}")
    # patch outputs
    patch_vectors(imported_list, output, rm_vectors)
    # check if result has at least one feature
    map_info = grass.parse_command(
        "v.info",
        map=output,
        flags="gt",
    )
    if int(map_info["centroids"]) > 0:
        imported_local_data = True
    # reset region
    general_cleanup(orig_region=orig_region)
    return imported_local_data
