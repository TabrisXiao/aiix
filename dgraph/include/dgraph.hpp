
#ifndef DGRAPH_H
#define DGRAPH_H
#include <vector>
#include <iostream>

namespace dgl
{

    class edge;

    class vertex
    {
    public:
        vertex() = default;
        vertex(vertex &rhs)
        {
            bExplored = rhs.bExplored;

            inEdges.reserve(rhs.inEdges.size());
            copy(inEdges.begin(), inEdges.end(), inEdges.begin());
            outEdges.reserve(rhs.outEdges.size());
            copy(outEdges.begin(), outEdges.end(), outEdges.begin());
        }
        vertex(vertex &&rhs) : inEdges(std::move(rhs.getInEdges())),
                               outEdges(std::move(rhs.getOutEdges())),
                               bExplored(rhs.bExplored),
                               _value(rhs._value)
        {
            rhs.~vertex();
        }
        ~vertex() {}
        //
        // attach this vertex to/from some edges
        //
        template <typename... ARGS>
        void attachTo(ARGS &...args)
        {
            auto edges = {&args...};
            for (auto e : edges)
            {
                outEdges.push_back(e);
                e->attachFrom(*this);
            }
        }

        template <typename... ARGS>
        void attachFrom(ARGS &...args)
        {
            auto edges = {&args...};
            for (auto e : edges)
            {
                inEdges.push_back(e);
                e->attachTo(*this);
            }
        }

        void detach();

        std::vector<edge *> &getInEdges() { return inEdges; }
        std::vector<edge *> &getOutEdges() { return outEdges; }

        template <typename callable>
        void walk(callable &fn);
        void reset() { bExplored = 0; }

        std::vector<edge *> inEdges;
        std::vector<edge *> outEdges;

        // assign an object as instance to this vertex.
        template <typename T>
        void assign(T *obj);

        // status variable used by walk algorithm
        bool bExplored = 0;
        void *instance = nullptr;
        int _value = 0;
        void print() { std::cout << "vertex value: " << _value << std::endl; }
    };

    class edge
    {
    public:
        edge() = default;
        void attachTo(vertex &v) { vertexTo = &v; }
        void attachFrom(vertex &v) { vertexFrom = &v; }
        void connect(vertex &vfrom, vertex &vto);

        vertex *getReceiver() { return vertexTo; }
        vertex *getSender() { return vertexFrom;}

        vertex *vertexFrom = nullptr, *vertexTo = nullptr;
        void *instance = nullptr;
    };

    class tree
    {
    public:
        tree() = default;

        template <typename callable>
        void BFWalk(callable &fn);

        template <typename callable>
        void DFWalk(callable &fn);

        vertex *entry_vertex;
    };

    class dgraph
    {
    public:
        dgraph() = default;

        template <typename callable>
        void walk(callable &fn);

        vertex *entry_vertex = nullptr;
    };

    class value;
    class module : public vertex
    {
    public:
        module() = default;

        // the major task and logic of the module should wrapped into
        // this `run` function, and it will be called exactly once when
        // running the program. The module will be run only if the key
        // `bReady` = 1.
        virtual void run() = 0;

        // Accept the value v as input for this module.
        // It will register the v as a edge attached to this module,
        // and return the pointer to itself. Module should create a pointer
        // to hold the input.
        template <typename T>
        T *handle(T &v)
        {
            attachFrom(dynamic_cast<value &>(v));
            return &v;
        }

        // this function checks if all input values are ready.
        bool isReady();

        bool bReady = 0;
        std::string _name = "";
    };

    class value : public edge
    {
    public:
        value() = default;
        bool isReady() { return bReady; }
        bool bReady = 0;
    };

    template <typename T>
    class dvalue : public value
    {
    public:
        dvalue() = default;
        dvalue(T v) : val(v) {}
        T data() { return val; }

        T val;
    };

    class dummyModule : public module
    {
    public:
        dummyModule() = default;
        void run() override final {}
    };
    // template <typename T, typename V>
    // class dgraphInstance : public dgraph
    // {
    // public:
    //     dgraphInstance() = default;

    //     void walk()
    //     {
    //         dgraph::walk([](vertex &v)
    //                      { (dynamic_cast<vertexInstance<V> &>(v)).operation(); });
    //     }
    // };

    // class value : public edgeInstance<value>
    // {
    // public:
    //     value() = default;
    // };

    // class module : public vertexInstance<module>
    // {
    // public:
    //     module() = default;
    //     void assignId(std::string &name) { _id = name; }
    //     void reserve(value &p) { attachTo(static_cast<edge &>(p)); }
    //     virtual void operation() {}
    //     std::string _id;
    //     bool bReady = 0;
    // };

    // class program : public dgraphInstance<program, module>
    // {
    // public:
    //     program() = default;
    //     template <class T, typename... ARG>
    //     T &create(std::string id, ARG... arg)
    //     {
    //         modules.emplace_back(static_cast<module>(T(arg...)));
    //         modules.back().assignId(id);
    //         return reinterpret_cast<T &>(modules.back());
    //     }

    //     void run() { walk(); }

    //     std::vector<module> modules;
    // };

    // class dummyModule : public module
    // {
    // public:
    //     dummyModule() = default;
    //     void operation() override { std::cout << _id << std::endl; }
    // };
}

#endif