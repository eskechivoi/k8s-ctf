FROM php:8.3-apache-bookworm
COPY web/ /var/www/html/
# Flag de prueba: la plataforma pone encima la de cada equipo.
RUN echo 'SUGUS{flag_de_prueba}' > /flag.txt
EXPOSE 80
