using System;
using System.IO;
using System.Text;

namespace StarFix.Tests;

/// <summary>Minimal in-place FITS edits for test copies: 80-byte cards in 2880-byte blocks
/// (FITS Standard 4.0 sections 3.3 and 4.1). Only the primary header, only same-size edits.</summary>
public static class Fits
{
    static (byte[] bytes, int end) ReadHeader(string path)
    {
        var bytes = File.ReadAllBytes(path);
        for (int i = 0; i + 80 <= bytes.Length; i += 80)
            if (Encoding.ASCII.GetString(bytes, i, 8) == "END     ") return (bytes, i);
        throw new InvalidDataException("no END card");
    }

    /// <summary>Replaces the value of an existing card with a string value ('...').</summary>
    public static void SetString(string path, string key, string value)
    {
        var (bytes, end) = ReadHeader(path);
        var card = $"{key,-8}= '{value}'".PadRight(80);
        for (int i = 0; i < end; i += 80)
            if (Encoding.ASCII.GetString(bytes, i, 8).TrimEnd() == key)
            {
                Encoding.ASCII.GetBytes(card, 0, 80, bytes, i);
                File.WriteAllBytes(path, bytes);
                return;
            }
        throw new InvalidDataException($"no {key} card");
    }

    public static string Get(string path, string key) => StarFix.Services.FitsHeaderService.Read(path).Get(key);

    /// <summary>Mirrors the image left-right and turns every WCS card into a COMMENT, so the
    /// copy has to be solved from scratch in the other parity.</summary>
    public static void MirrorAndStripWcs(string path)
    {
        var (bytes, end) = ReadHeader(path);
        int dataStart = (end / 2880 + 1) * 2880;
        var h = StarFix.Services.FitsHeaderService.Read(path);
        int bitpix = Math.Abs(h.GetInt("BITPIX")!.Value) / 8, nx = h.GetInt("NAXIS1")!.Value, ny = h.GetInt("NAXIS2")!.Value;
        for (int i = 0; i < end; i += 80)
        {
            var k = Encoding.ASCII.GetString(bytes, i, 8).TrimEnd();
            if (System.Text.RegularExpressions.Regex.IsMatch(k,
                    @"^(CTYPE|CRVAL|CRPIX|CD\d_|CDELT|CROTA|PC\d_|CUNIT|A_|B_|AP_|BP_|PLTSOLVD|WCSAXES|RADESYS)"))
                Encoding.ASCII.GetBytes("COMMENT ", 0, 8, bytes, i);
        }
        var px = new byte[bitpix];
        for (int y = 0; y < ny; y++)
        {
            int row = dataStart + y * nx * bitpix;
            for (int a = 0, b = nx - 1; a < b; a++, b--)
            {
                Buffer.BlockCopy(bytes, row + a * bitpix, px, 0, bitpix);
                Buffer.BlockCopy(bytes, row + b * bitpix, bytes, row + a * bitpix, bitpix);
                Buffer.BlockCopy(px, 0, bytes, row + b * bitpix, bitpix);
            }
        }
        File.WriteAllBytes(path, bytes);
    }
}
