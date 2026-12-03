CREATE TABLE objects (
    id bigint PRIMARY KEY,
    timestamp bigint,
    value varchar(150)
);
CREATE TABLE edges (
    id1 bigint,
    id2 bigint,
    type smallint,
    timestamp bigint,
    value varchar(150),
    PRIMARY KEY (id1, id2, type)
);
