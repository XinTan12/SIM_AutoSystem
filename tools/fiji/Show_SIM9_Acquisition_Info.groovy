// Fiji read-only TIFF Info reader. Reads ImageJ's documented IFD metadata
// (IJMetadataByteCounts=50838 and IJMetadata=50839), including BigTIFF.
// The default Fiji Bio-Formats opener replaces ImagePlus.Info with its own
// summary; this script recovers the original Info embedded in the TIFF.
import ij.IJ
import ij.io.OpenDialog
import ij.text.TextWindow
import loci.formats.tiff.TiffParser
import java.awt.GraphicsEnvironment
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.charset.StandardCharsets

String readEmbeddedInfo(String path) {
    TiffParser parser = new TiffParser(path)
    try {
        def ifd = parser.getFirstIFD()
        if (ifd == null) throw new IOException("No first TIFF image directory")
        def countsObj = ifd.getIFDValue(50838)
        def dataObj = ifd.getIFDValue(50839)
        if (countsObj == null || dataObj == null)
            throw new IOException("No embedded ImageJ Info (TIFF tags 50838/50839)")
        // Bio-Formats returns TIFF BYTE values as nonnegative short[].
        long[] counts = countsObj.collect { ((Number)it).longValue() } as long[]
        byte[] data = dataObj.collect { (byte)(((Number)it).intValue() & 0xff) } as byte[]
        if (counts.length < 2 || data.length < 12)
            throw new IOException("ImageJ metadata header is incomplete")
        String magic = new String(data, 0, 4, StandardCharsets.US_ASCII)
        boolean le
        if (magic == 'JIJI') le = true
        else if (magic == 'IJIJ') le = false
        else throw new IOException("Not an ImageJ metadata header")
        ByteBuffer header = ByteBuffer.wrap(data).order(le ? ByteOrder.LITTLE_ENDIAN : ByteOrder.BIG_ENDIAN)
        long headerLen = counts[0]
        if (headerLen < 12 || headerLen > data.length || ((headerLen - 4) % 8) != 0)
            throw new IOException("Invalid ImageJ metadata header size")
        long off = headerLen
        int countIndex = 1
        String result = null
        for (int h = 4; h < headerLen; h += 8) {
            int type = header.getInt(h)
            int entries = header.getInt(h + 4)
            if (entries < 0 || (long)countIndex + entries > counts.length)
                throw new IOException("Invalid ImageJ metadata entry count")
            for (int j = 0; j < entries; j++, countIndex++) {
                long len = counts[countIndex]
                if (len < 0 || off + len > data.length)
                    throw new IOException("ImageJ metadata block exceeds TIFF data")
                // ImageJ's documented info type constant (ASCII 'info').
                if (type == 0x696e666f && result == null) {
                    if ((len % 2) != 0) throw new IOException("Invalid UTF-16 Info length")
                    result = new String(data, (int)off, (int)len,
                        le ? StandardCharsets.UTF_16LE : StandardCharsets.UTF_16BE)
                }
                off += len
            }
        }
        if (result == null) throw new IOException("No Info entry in ImageJ metadata")
        return result
    } finally {
        parser.close()
    }
}

if (GraphicsEnvironment.isHeadless()) {
    if (!binding.hasVariable('args') || args.length != 1) throw new IllegalArgumentException("Specify one TIFF filename")
    print(readEmbeddedInfo(args[0]))
} else {
    OpenDialog chooser = new OpenDialog("Select SIM9 TIFF to read embedded acquisition info", "")
    String path = chooser.getPath()
    if (path != null) {
        try {
            String content = readEmbeddedInfo(path)
            new TextWindow("SIM9 Acquisition Info — " + new File(path).name, content, 920, 600)
        } catch (Exception ex) {
            IJ.error("SIM9 Acquisition Info", ex.message ?: ex.toString())
        }
    }
}
