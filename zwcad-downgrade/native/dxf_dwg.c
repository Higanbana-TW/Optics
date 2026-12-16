/* Small LibreDWG entry points for the browser build. GPL-3.0-or-later. */
#include <string.h>

#include "dwg.h"

int dwg_to_dxf_file(const char *dwg_path, const char *dxf_path)
{
  Dwg_Data dwg;
  int error;

  memset(&dwg, 0, sizeof dwg);
  error = dwg_read_file(dwg_path, &dwg);
  if (error >= DWG_ERR_CRITICAL)
    {
      dwg_free(&dwg);
      return error ? error : 1;
    }
  error = dxf_write_file(dxf_path, &dwg, 0);
  dwg_free(&dwg);
  return error;
}

int dxf_to_dwg_file(const char *dxf_path, const char *dwg_path, const char *version)
{
  Dwg_Data dwg;
  Dwg_Version_Type ver;
  int error;

  memset(&dwg, 0, sizeof dwg);
  ver = dwg_version_as(version);
  if (ver == R_INVALID)
    return 1;
  dwg.header.version = ver;
  error = dxf_read_file(dxf_path, &dwg);
  if (error >= DWG_ERR_CRITICAL)
    {
      dwg_free(&dwg);
      return error ? error : 1;
    }
  dwg.header.version = ver;
  if (dwg.header.from_version == R_INVALID)
    dwg.header.from_version = ver;
  error = dwg_write_file(dwg_path, &dwg);
  dwg_free(&dwg);
  return error;
}
