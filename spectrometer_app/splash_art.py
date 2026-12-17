"""Paint the startup illustration without importing the plotting stack."""

from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPicture, QPolygonF, QRadialGradient


type Point = tuple[float, float]

# Projected from tools/render_czerny_turner.py::trace_paths into the splash design
# at 55 px per schematic unit, origin (541, 293), with the y axis flipped. Each
# family lists the chief ray first, followed by the two marginal rays.
_SLIT = (631.75, 217.10)
_GRATING = (541.00, 293.00)
_INCIDENT = (
    (_SLIT, (431.00, 102.47), _GRATING),
    (_SLIT, (422.19, 111.56), (528.49, 295.43)),
    (_SLIT, (440.04, 93.63), (553.85, 290.50)),
)
_DISPERSED = {
    450: (
        (_GRATING, (638.07, 89.97), (441.41, 201.61)),
        ((528.49, 295.43), (630.30, 82.88), (441.38, 201.56)),
        ((553.85, 290.50), (646.19, 97.71), (441.47, 201.73)),
    ),
    550: (
        (_GRATING, (650.90, 102.37), (450.18, 216.97)),
        ((528.49, 295.43), (643.93, 95.52), (450.22, 217.05)),
        ((553.85, 290.50), (658.17, 109.84), (450.21, 217.03)),
    ),
    650: (
        (_GRATING, (663.70, 115.73), (459.69, 233.63)),
        ((528.49, 295.43), (657.59, 109.23), (459.79, 233.80)),
        ((553.85, 290.50), (670.10, 122.82), (459.71, 233.66)),
    ),
}
_RAY_COLORS = {None: '#dae4ee', 450: '#92b9f0', 550: '#8fd1a5', 650: '#f0a1a8'}
# Quadratic curves through the two edges and the vertex of each modeled mirror.
_MIRRORS = (
    ((415.84, 118.42), (430.64, 102.12), (446.88, 87.24)),
    ((621.90, 75.56), (652.16, 101.32), (677.77, 131.70)),
)
_GRATING_SURFACE = ((509.15, 299.19), (572.85, 286.81))
_DETECTOR_SURFACE = ((439.61, 198.47), (460.89, 235.73))
_SLIT_EDGES = (
    ((633.11, 214.71), (638.30, 205.64)),
    ((630.39, 219.49), (625.20, 228.56)),
)


def _lerp(start: Point, end: Point, fraction: float) -> Point:
    return (start[0] + (end[0] - start[0]) * fraction,
            start[1] + (end[1] - start[1]) * fraction)


def _point_at(points: tuple[Point, ...], progress: float) -> Point:
    leg = min(int(progress), len(points) - 2)
    return _lerp(points[leg], points[leg + 1], progress - leg)


def pulse_positions(progress: float) -> tuple[tuple[int | None, Point], ...]:
    """Return pulse centers and wavelength labels in the splash's design coordinates.

    The integer milestones are the slit, collimating mirror, grating, focusing
    mirror and detector array. The neutral pulse splits on leaving the grating.
    This progression describes startup milestones and has no optical time scale.
    """
    progress = max(0.0, min(progress, 4.0))
    if progress <= 2.0:
        return ((None, _point_at(_INCIDENT[0], progress)),)
    return tuple((wavelength, _point_at(paths[0], progress - 2.0))
                 for wavelength, paths in _DISPERSED.items())


def _pen(color, width):
    return QPen(QColor(color), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin)


def _stroke(painter, points, color, width):
    painter.setPen(_pen(color, width))
    painter.drawPolyline(QPolygonF([QPointF(*point) for point in points]))


def _dot(painter, point, radius, brush):
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(brush)
    painter.drawEllipse(QPointF(*point), radius, radius)


def _label(painter, rect, text, size, *, heading=False, center=False):
    font = QFont('Segoe UI')
    font.setPixelSize(size)
    if heading:
        font.setWeight(QFont.Weight.DemiBold)
    painter.setFont(font)
    painter.setPen(QColor('#e8ebee' if heading else '#aebbc8'))
    horizontal = Qt.AlignmentFlag.AlignHCenter if center else Qt.AlignmentFlag.AlignLeft
    painter.drawText(QRectF(*rect), horizontal | Qt.AlignmentFlag.AlignVCenter, text)


@lru_cache(maxsize=1)
def _optics_background():
    """Record the fixed panel so animation ticks only calculate the pulse."""
    picture = QPicture()
    painter = QPainter(picture)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(_pen('#2b3b48', 1))
    painter.setBrush(QColor('#121d28'))
    painter.drawRoundedRect(QRectF(372, 29, 333, 347), 12, 12)
    painter.setPen(_pen('#2a3a48', 1.2))
    painter.drawPoints(QPolygonF([QPointF(x, y) for x in range(389, 696, 16)
                                 for y in range(45, 336, 16)]))
    for wavelength, paths in {None: _INCIDENT, **_DISPERSED}.items():
        chief, *marginal = paths
        faint = QColor(_RAY_COLORS[wavelength])
        faint.setAlphaF(0.25)
        for path in marginal:
            _stroke(painter, path, faint, 0.9)
        _stroke(painter, chief, _RAY_COLORS[wavelength], 1.65)

    painter.setBrush(Qt.BrushStyle.NoBrush)
    for start, control, end in _MIRRORS:
        path = QPainterPath(QPointF(*start))
        path.quadTo(QPointF(*control), QPointF(*end))
        for color, width in (('#34485c', 6), ('#c9d9e8', 2.3)):
            painter.setPen(_pen(color, width))
            painter.drawPath(path)

    _stroke(painter, _GRATING_SURFACE, '#354b5d', 7)
    for index in range(1, 24):
        x, y = _lerp(*_GRATING_SURFACE, index / 24)
        _stroke(painter, ((x, y), (x + 1.0, y + 5.13)), '#718da4', 0.8)
    _stroke(painter, _GRATING_SURFACE, '#b5cadc', 2.3)
    _stroke(painter, _DETECTOR_SURFACE, '#354b5d', 6)
    _stroke(painter, _DETECTOR_SURFACE, '#b0bfd0', 2)
    for wavelength, paths in _DISPERSED.items():
        _dot(painter, paths[0][-1], 2.6, QColor(_RAY_COLORS[wavelength]))
    for edge in _SLIT_EDGES:
        _stroke(painter, edge, '#c9d9e8', 2.2)

    _stroke(painter, ((390, 337), (685, 337)), '#2b3b48', 1)
    for x, wavelength in zip((410, 504, 598), _DISPERSED):
        _stroke(painter, ((x, 355), (x + 12, 355)), _RAY_COLORS[wavelength], 2)

    painter.end()
    return picture


def _paint_pulse(painter, point: Point, color: QColor, points, travelled, at_detector):
    start = max(0.0, travelled - 0.15)
    bend = (points[1],) if start < 1.0 < travelled else ()
    tail = (_point_at(points, start), *bend, point)
    aura = QColor(color)
    aura.setAlphaF(0.20)
    core = QColor.fromRgbF(*(0.72 * channel + 0.28 for channel in color.getRgbF()[:3]))
    _stroke(painter, tail, aura, 8)
    _stroke(painter, tail, core, 2.5)

    # Keep a faint halo around each colored arrival on the detector array.
    radius = 13 if at_detector else 10
    halo = QRadialGradient(QPointF(*point), radius)
    halo.setColorAt(0.0, color)
    halo.setColorAt(0.45, aura)
    halo.setColorAt(1.0, Qt.GlobalColor.transparent)
    _dot(painter, point, radius, halo)
    _dot(painter, point, 2.5, core)


def paint_optics(painter: QPainter, progress: float):
    """Draw the crossed optics panel and pulse at a startup progress of 0 to 4."""
    progress = max(0.0, min(progress, 4.0))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.drawPicture(QPointF(0, 0), _optics_background())
    # Lay out labels with the screen's current font metrics, outside the cached picture.
    _label(painter, (390, 44, 298, 22), 'Crossed Czerny–Turner optics', 16, heading=True)
    _label(painter, (390, 68, 298, 17), 'Illustrative first-order ray paths', 12)

    _label(painter, (406, 242, 78, 17), 'Detector', 11, center=True)
    _label(painter, (615, 226, 46, 17), 'Slit', 11, center=True)
    _label(painter, (476, 310, 130, 17), 'Reflection grating', 11, center=True)
    for x, wavelength in zip((410, 504, 598), _DISPERSED):
        _label(painter, (x + 19, 347, 56, 16), f'{wavelength} nm', 11)
    for wavelength, point in pulse_positions(progress):
        if wavelength is None:
            points, travelled = _INCIDENT[0], progress
        else:
            points, travelled = _DISPERSED[wavelength][0], progress - 2.0
        _paint_pulse(painter, point, QColor(_RAY_COLORS[wavelength]), points, travelled, progress == 4.0)
    painter.restore()
