using System;

namespace StarFix.Services;

/// <summary>CDELT1/2 and CROTA1/2 the way ASTAP writes them, for the --astap-compat .ini
/// sidecar: the same formulas solve.py's wcs_cd_cards uses for the FITS header, derived
/// 2026-12-18 from astap_cli output in both parities. With s = +1 if det(CD) &gt; 0 else -1:
/// CDELT1 = s * |CD row 1|, CDELT2 = |CD row 2|, CROTA1 = atan2(-CD1_2, s*CD1_1),
/// CROTA2 = atan2(s*CD2_1, CD2_2), in degrees. Checked against a real ASTAP .ini
/// (CD1_1=-2.8033e-5 CD1_2=-6.5982e-5 CD2_1=6.5939e-5 CD2_2=-2.7984e-5):
/// "CDELT1= 7.169E-005 ... CROTA1= 1.13018E+002 CROTA2= 1.12996E+002". The .ini used to give
/// atan2(CD2_1, CD1_1) for both and an unsigned CDELT1, 180 degrees off on a mirrored frame.</summary>
public static class AstapIniConvention
{
    public static (double Cdelt1, double Cdelt2, double Crota1, double Crota2) From(
        double cd11, double cd12, double cd21, double cd22)
    {
        double s = cd11 * cd22 - cd12 * cd21 > 0 ? 1.0 : -1.0;
        const double Deg = 180.0 / Math.PI;
        return (s * Math.Sqrt(cd11 * cd11 + cd12 * cd12),
                Math.Sqrt(cd21 * cd21 + cd22 * cd22),
                Math.Atan2(-cd12, s * cd11) * Deg,
                Math.Atan2(s * cd21, cd22) * Deg);
    }
}
