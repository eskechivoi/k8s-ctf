FROM alpine:3.22
RUN apk add --no-cache socat
# El mismo fichero que se descargan los jugadores; compile.sh lo genera desde torno.c.
COPY --chmod=755 torno /torno
RUN echo 'SUGUS{flag_de_prueba}' > /flag.txt
USER nobody
EXPOSE 1337/tcp
CMD ["socat", "-T60", "TCP-LISTEN:1337,reuseaddr,fork,max-children=50", "EXEC:/torno,stderr"]
