<?php
$section = $_GET['seccion'] ?? 'menu.html';
// The vulnerability: the filter runs once, so "....//" becomes "../".
$path = __DIR__ . '/secciones/' . str_replace('../', '', is_string($section) ? $section : '');
?>
<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width">
  <title>La cantina</title>
  <style>
    body { font: 18px/1.6 system-ui, sans-serif; background: #fff8ec; color: #3a2a1c; max-width: 38rem; margin: 3rem auto; padding: 0 1rem }
    nav a { margin-right: 1rem; color: #a5431b }
    article { margin-top: 1.5rem; padding-top: 1rem; border-top: 3px solid #a5431b }
  </style>
</head>
<body>
  <h1>La cantina</h1>
  <nav>
    <a href="/?seccion=menu.html">Menú</a>
    <a href="/?seccion=horario.html">Horario</a>
    <a href="/?seccion=contacto.html">Contacto</a>
  </nav>
  <article><?php
  if (is_file($path)) {
      readfile($path);
  } else {
      http_response_code(404);
      echo '<p>Esa sección no existe.</p>';
  }
  ?></article>
</body>
</html>
